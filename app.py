import os
import io
import re
import secrets
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from datetime import datetime, timedelta, date, time

from flask import Flask, render_template, request, redirect, url_for, flash, abort, send_file
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, login_user, logout_user, login_required, current_user, UserMixin
from flask_mail import Mail, Message
from werkzeug.security import generate_password_hash, check_password_hash

from flask_socketio import SocketIO, join_room, emit
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas as pdf_canvas

try:
    from twilio.rest import Client as TwilioClient
except Exception:
    TwilioClient = None  # Twilio optional


BASE_DIR = os.path.dirname(os.path.abspath(__file__))

app = Flask(__name__)
app.config["SECRET_KEY"] = "change-this-secret-key"
app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///" + os.path.join(BASE_DIR, "hospital.db")
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

# Flask-Mail configuration (read from environment)
app.config["MAIL_SERVER"]   = os.getenv("SMTP_HOST", "smtp.gmail.com")
app.config["MAIL_PORT"]     = int(os.getenv("SMTP_PORT", "587"))
app.config["MAIL_USE_TLS"]  = True
app.config["MAIL_USERNAME"] = os.getenv("SMTP_USER", "")
app.config["MAIL_PASSWORD"] = os.getenv("SMTP_PASS", "")
app.config["MAIL_DEFAULT_SENDER"] = os.getenv("SMTP_FROM", os.getenv("SMTP_USER", "noreply@hospital.local"))

db = SQLAlchemy(app)
mail = Mail(app)

login_manager = LoginManager(app)
login_manager.login_view = "login"

# Windows-friendly Socket.IO async mode:
socketio = SocketIO(app, async_mode="threading")

EMAIL_REGEX = re.compile(r"^[a-zA-Z0-9_.+\-]+@[a-zA-Z0-9\-]+(\.[a-zA-Z0-9\-.]+)?$")

# Base URL for email links (update in production)
APP_BASE_URL = os.getenv("APP_BASE_URL", "http://127.0.0.1:5000")


# ─────────────────────────────────────────
# Models
# ─────────────────────────────────────────
class Department(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), unique=True, nullable=False)

    def __repr__(self):
        return f"<Department {self.name}>"


class ClinicRoom(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), unique=True, nullable=False)
    department_id = db.Column(db.Integer, db.ForeignKey("department.id"), nullable=False)

    department = db.relationship("Department", foreign_keys=[department_id])

    def __repr__(self):
        return f"<Room {self.name}>"


class User(db.Model, UserMixin):
    id = db.Column(db.Integer, primary_key=True)
    role = db.Column(db.String(20), nullable=False)          # patient / doctor / admin
    name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    phone = db.Column(db.String(30), nullable=True)

    # Doctor-only
    specialty = db.Column(db.String(120), nullable=True)
    qualification = db.Column(db.String(255), nullable=True)  # e.g. MBBS, MD Cardiology
    department_id = db.Column(db.Integer, db.ForeignKey("department.id"), nullable=True)
    department = db.relationship("Department", foreign_keys=[department_id])
    consultation_fee = db.Column(db.Float, nullable=True)

    def set_password(self, pw: str):
        self.password_hash = generate_password_hash(pw)

    def check_password(self, pw: str) -> bool:
        return check_password_hash(self.password_hash, pw)

    def avg_rating(self):
        ratings = DoctorRating.query.filter_by(doctor_id=self.id).all()
        if not ratings:
            return None
        return round(sum(r.rating for r in ratings) / len(ratings), 1)

    def rating_count(self):
        return DoctorRating.query.filter_by(doctor_id=self.id).count()


class AvailabilitySlot(db.Model):
    """
    is_active   – doctor-controlled (manually disabled).
    is_available – system-controlled: False once a patient books this slot,
                   restored to True if the appointment is cancelled.
    """
    id = db.Column(db.Integer, primary_key=True)

    doctor_id     = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    start_dt      = db.Column(db.DateTime, nullable=False, index=True)
    end_dt        = db.Column(db.DateTime, nullable=False, index=True)
    is_active     = db.Column(db.Boolean, default=True)
    is_available  = db.Column(db.Boolean, default=True)   # ← NEW: False = already booked

    department_id = db.Column(db.Integer, db.ForeignKey("department.id"), nullable=False)
    room_id       = db.Column(db.Integer, db.ForeignKey("clinic_room.id"), nullable=False)

    doctor     = db.relationship("User", foreign_keys=[doctor_id])
    department = db.relationship("Department", foreign_keys=[department_id])
    room       = db.relationship("ClinicRoom", foreign_keys=[room_id])

    # back-reference to the 20-min sub-slots generated from this window
    booking_slots = db.relationship("BookingSlot", back_populates="availability_slot", lazy="dynamic")


class BookingSlot(db.Model):
    """
    A 20-minute bookable sub-slot automatically generated from an AvailabilitySlot window.
    is_booked = True  → locked (patient cannot select it).
    is_booked = False → available for booking.
    """
    id = db.Column(db.Integer, primary_key=True)

    availability_slot_id = db.Column(db.Integer, db.ForeignKey("availability_slot.id"),
                                     nullable=False, index=True)
    start_dt  = db.Column(db.DateTime, nullable=False, index=True)
    end_dt    = db.Column(db.DateTime, nullable=False)
    is_booked = db.Column(db.Boolean, default=False, nullable=False)

    availability_slot = db.relationship("AvailabilitySlot", back_populates="booking_slots")


class Appointment(db.Model):
    id = db.Column(db.Integer, primary_key=True)

    doctor_id       = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    patient_id      = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    slot_id         = db.Column(db.Integer, db.ForeignKey("availability_slot.id"), nullable=True)
    booking_slot_id = db.Column(db.Integer, db.ForeignKey("booking_slot.id"), nullable=True)  # 20-min sub-slot

    start_dt = db.Column(db.DateTime, nullable=False, index=True)
    end_dt   = db.Column(db.DateTime, nullable=False, index=True)

    reason       = db.Column(db.String(255), nullable=True)
    status       = db.Column(db.String(20), nullable=False, default="BOOKED")
    created_at   = db.Column(db.DateTime, default=datetime.utcnow)
    token_number = db.Column(db.String(40), nullable=False, index=True)

    department_id = db.Column(db.Integer, db.ForeignKey("department.id"), nullable=False)
    room_id       = db.Column(db.Integer, db.ForeignKey("clinic_room.id"), nullable=False)

    doctor       = db.relationship("User", foreign_keys=[doctor_id])
    patient      = db.relationship("User", foreign_keys=[patient_id])
    department   = db.relationship("Department", foreign_keys=[department_id])
    room         = db.relationship("ClinicRoom", foreign_keys=[room_id])
    slot         = db.relationship("AvailabilitySlot", foreign_keys=[slot_id])
    booking_slot = db.relationship("BookingSlot", foreign_keys=[booking_slot_id])


class MedicalHistory(db.Model):
    id                 = db.Column(db.Integer, primary_key=True)
    patient_id         = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, unique=True)
    blood_group        = db.Column(db.String(5))
    allergies          = db.Column(db.Text)
    chronic_conditions = db.Column(db.Text)
    notes              = db.Column(db.Text)
    updated_at         = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    patient = db.relationship("User", foreign_keys=[patient_id])


class Prescription(db.Model):
    id             = db.Column(db.Integer, primary_key=True)
    appointment_id = db.Column(db.Integer, db.ForeignKey("appointment.id"), nullable=False, unique=True)
    diagnosis      = db.Column(db.Text, nullable=False)
    medications    = db.Column(db.Text, nullable=False)
    advice         = db.Column(db.Text)
    created_at     = db.Column(db.DateTime, default=datetime.utcnow)

    appointment = db.relationship("Appointment", backref=db.backref("prescription", uselist=False))


class DoctorRating(db.Model):
    id             = db.Column(db.Integer, primary_key=True)
    appointment_id = db.Column(db.Integer, db.ForeignKey("appointment.id"), nullable=False, unique=True)
    patient_id     = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    doctor_id      = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    rating         = db.Column(db.Integer, nullable=False)   # 1-5
    review         = db.Column(db.Text, nullable=True)
    created_at     = db.Column(db.DateTime, default=datetime.utcnow)

    appointment = db.relationship("Appointment", backref=db.backref("rating", uselist=False))
    patient     = db.relationship("User", foreign_keys=[patient_id])
    doctor      = db.relationship("User", foreign_keys=[doctor_id])


@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))


# ─────────────────────────────────────────
# Setup / Seeding + Auto-migration
# ─────────────────────────────────────────
def ensure_seed_data():
    db.create_all()

    # ── Idempotent SQLite column migrations ──────────────────────────────
    try:
        import sqlite3 as _sq
        _c = _sq.connect(os.path.join(BASE_DIR, "hospital.db"))
        _cur = _c.cursor()

        # user table
        _cur.execute("PRAGMA table_info(user)")
        _ucols = [r[1] for r in _cur.fetchall()]
        if "consultation_fee" not in _ucols:
            _cur.execute("ALTER TABLE user ADD COLUMN consultation_fee REAL")
        if "qualification" not in _ucols:
            _cur.execute("ALTER TABLE user ADD COLUMN qualification TEXT")


        # medical_history table
        _cur.execute("PRAGMA table_info(medical_history)")
        _mhcols = [r[1] for r in _cur.fetchall()]
        if "notes" not in _mhcols:
            _cur.execute("ALTER TABLE medical_history ADD COLUMN notes TEXT")

        # availability_slot table – add is_available
        _cur.execute("PRAGMA table_info(availability_slot)")
        _ascols = [r[1] for r in _cur.fetchall()]
        if "is_available" not in _ascols:
            _cur.execute("ALTER TABLE availability_slot ADD COLUMN is_available INTEGER NOT NULL DEFAULT 1")

        # appointment table – add slot_id and booking_slot_id
        _cur.execute("PRAGMA table_info(appointment)")
        _apcols = [r[1] for r in _cur.fetchall()]
        if "slot_id" not in _apcols:
            _cur.execute("ALTER TABLE appointment ADD COLUMN slot_id INTEGER REFERENCES availability_slot(id)")
        if "booking_slot_id" not in _apcols:
            _cur.execute("ALTER TABLE appointment ADD COLUMN booking_slot_id INTEGER REFERENCES booking_slot(id)")

        _c.commit()
        _c.close()
    except Exception:
        pass

    # ── Seed admin ────────────────────────────────────────────────────────
    if not User.query.filter_by(role="admin").first():
        admin = User(role="admin", name="Admin", email="admin@local")
        admin.set_password("admin123")
        db.session.add(admin)
        db.session.commit()

    # ── Seed departments ──────────────────────────────────────────────────
    if Department.query.count() == 0:
        for n in ["General", "Cardiology", "Orthopedics", "Dermatology"]:
            db.session.add(Department(name=n))
        db.session.commit()

    # ── Seed rooms ────────────────────────────────────────────────────────
    if ClinicRoom.query.count() == 0:
        for d in Department.query.order_by(Department.id.asc()).all():
            db.session.add(ClinicRoom(name=f"{d.name} - Room 1", department_id=d.id))
            db.session.add(ClinicRoom(name=f"{d.name} - Room 2", department_id=d.id))
        db.session.commit()


@app.before_request
def _before():
    ensure_seed_data()


# ─────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────
def require_role(*roles):
    if current_user.is_anonymous:
        abort(401)
    if current_user.role not in roles:
        abort(403)


def generate_token(prefix="OP"):
    today = datetime.now().strftime("%Y-%m-%d")
    return f"{prefix}-{today}-{secrets.token_hex(2).upper()}"


def slot_contains(slot: AvailabilitySlot, appt_start: datetime, appt_end: datetime) -> bool:
    return slot.is_active and slot.start_dt <= appt_start and slot.end_dt >= appt_end


BOOKING_SLOT_MINUTES = 20   # configurable granularity


def generate_booking_slots(avail_slot: AvailabilitySlot) -> int:
    """
    Divide an AvailabilitySlot window into BOOKING_SLOT_MINUTES-minute BookingSlots.
    Only creates slots that don't already exist for this availability_slot_id.
    Returns the number of new slots created.
    """
    current = avail_slot.start_dt
    step    = timedelta(minutes=BOOKING_SLOT_MINUTES)
    created = 0

    # Fetch existing start times to avoid duplicates (e.g. if called twice)
    existing_starts = {
        bs.start_dt for bs in
        BookingSlot.query.filter_by(availability_slot_id=avail_slot.id).all()
    }

    while current + step <= avail_slot.end_dt:
        nxt = current + step
        if current not in existing_starts:
            db.session.add(BookingSlot(
                availability_slot_id=avail_slot.id,
                start_dt=current,
                end_dt=nxt,
                is_booked=False,
            ))
            created += 1
        current = nxt

    return created



def _notify_socket(user_id: int, payload: dict):
    socketio.emit("notify", payload, room=f"user_{user_id}")


# ── Email helpers ─────────────────────────────────────────────────────────────

def send_email_plain(to_email: str, subject: str, body: str):
    """Fallback plain-text email via raw SMTP (no Flask-Mail needed)."""
    host = os.getenv("SMTP_HOST")
    port = int(os.getenv("SMTP_PORT", "587"))
    user = os.getenv("SMTP_USER")
    pw   = os.getenv("SMTP_PASS")
    frm  = os.getenv("SMTP_FROM", user)
    if not host or not user or not pw or not to_email:
        return
    from email.message import EmailMessage
    msg = EmailMessage()
    msg["From"] = frm
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(body)
    with smtplib.SMTP(host, port) as s:
        s.starttls()
        s.login(user, pw)
        s.send_message(msg)


def send_completion_email(appt: "Appointment"):
    """
    Send a rich HTML email to the patient when an appointment is COMPLETED.
    Uses Flask-Mail. Falls back to plain SMTP if Flask-Mail is not configured.
    Contains:
      • Link to Rate Doctor page
      • Link to download Prescription receipt PDF
    """
    patient = appt.patient
    if not patient.email:
        return

    rate_url   = f"{APP_BASE_URL}{url_for('rate_doctor',        appt_id=appt.id)}"
    rx_url     = f"{APP_BASE_URL}{url_for('appointment_receipt', appt_id=appt.id)}"
    doctor_name = appt.doctor.name

    html_body = f"""
<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family:Inter,Arial,sans-serif;background:#f8fafc;padding:0;margin:0;">
  <div style="max-width:560px;margin:32px auto;background:#fff;border-radius:16px;overflow:hidden;
              box-shadow:0 8px 24px rgba(0,0,0,.08);">
    <div style="background:linear-gradient(90deg,#6D5EF1,#06B6D4);padding:28px 32px;">
      <h2 style="color:#fff;margin:0;">🏥 Appointment Completed</h2>
      <p style="color:rgba(255,255,255,.85);margin:6px 0 0;">
        Your visit with <strong>Dr. {doctor_name}</strong> is complete.
      </p>
    </div>
    <div style="padding:28px 32px;">
      <p style="color:#374151;">Hi <strong>{patient.name}</strong>,</p>
      <p style="color:#6b7280;line-height:1.7;">
        Your appointment (Token: <code style="background:#f3f4f6;padding:2px 6px;border-radius:6px;">
        {appt.token_number}</code>) on
        <strong>{appt.start_dt.strftime('%d %b %Y at %H:%M')}</strong>
        has been marked <span style="color:#059669;font-weight:600;">COMPLETED</span>.
      </p>

      <div style="margin:24px 0;display:flex;gap:12px;">
        <a href="{rate_url}"
           style="background:#6D5EF1;color:#fff;padding:12px 22px;border-radius:10px;
                  text-decoration:none;font-weight:600;display:inline-block;">
          ⭐ Rate Dr. {doctor_name}
        </a>
        &nbsp;
        <a href="{rx_url}"
           style="background:#0ea5e9;color:#fff;padding:12px 22px;border-radius:10px;
                  text-decoration:none;font-weight:600;display:inline-block;">
          📄 View Prescription / Receipt
        </a>
      </div>

      <p style="color:#9ca3af;font-size:.875rem;">
        If you have any questions, please contact us at the hospital front desk.
      </p>
    </div>
    <div style="background:#f8fafc;padding:16px 32px;text-align:center;color:#9ca3af;font-size:.8rem;">
      © 2026 Hospital Appointment System
    </div>
  </div>
</body>
</html>
"""
    try:
        msg = Message(
            subject=f"Appointment Completed — Dr. {doctor_name}",
            recipients=[patient.email],
            html=html_body,
        )
        mail.send(msg)
    except Exception:
        # Fallback to plain SMTP if Flask-Mail is not configured
        try:
            plain = (
                f"Hi {patient.name},\n\n"
                f"Your appointment (Token: {appt.token_number}) with Dr. {doctor_name} "
                f"on {appt.start_dt.strftime('%d %b %Y')} is now COMPLETED.\n\n"
                f"Rate your doctor: {rate_url}\n"
                f"View prescription/receipt: {rx_url}\n\n"
                "— Hospital Appointment System"
            )
            send_email_plain(patient.email, f"Appointment Completed — Dr. {doctor_name}", plain)
        except Exception:
            pass


def send_cancellation_email(appt: "Appointment", cancelled_by: str):
    """
    Send a rich HTML email to both patient and doctor when an appointment is CANCELLED.
    """
    patient = appt.patient
    doctor = appt.doctor

    # Patient Email
    if patient.email:
        patient_subject = f"Appointment Cancelled — Dr. {doctor.name}"
        patient_html = f"""
        <!DOCTYPE html>
        <html>
        <head><meta charset="utf-8"></head>
        <body style="font-family:Inter,Arial,sans-serif;background:#f8fafc;padding:0;margin:0;">
          <div style="max-width:560px;margin:32px auto;background:#fff;border-radius:16px;overflow:hidden;
                      box-shadow:0 8px 24px rgba(0,0,0,.08);">
            <div style="background:linear-gradient(90deg,#EF4444,#F87171);padding:28px 32px;">
              <h2 style="color:#fff;margin:0;">⚠️ Appointment Cancelled</h2>
              <p style="color:rgba(255,255,255,.9);margin:6px 0 0;">
                Your visit with <strong>Dr. {doctor.name}</strong> has been cancelled.
              </p>
            </div>
            <div style="padding:28px 32px;">
              <p style="color:#374151;">Hi <strong>{patient.name}</strong>,</p>
              <p style="color:#6b7280;line-height:1.7;">
                Your appointment (Token: <code style="background:#f3f4f6;padding:2px 6px;border-radius:6px;">
                {appt.token_number}</code>) on
                <strong>{appt.start_dt.strftime('%d %b %Y at %H:%M')}</strong>
                was cancelled by <strong>{'you' if cancelled_by == 'patient' else 'the doctor'}</strong>.
              </p>
              <p style="color:#9ca3af;font-size:.875rem;">
                If you need to reschedule, please visit your patient dashboard.
              </p>
            </div>
          </div>
        </body>
        </html>
        """
        try:
            msg = Message(subject=patient_subject, recipients=[patient.email], html=patient_html)
            mail.send(msg)
        except Exception:
            try:
                send_email_plain(
                    patient.email, patient_subject,
                    f"Hi {patient.name},\n\nYour appointment (Token: {appt.token_number}) with Dr. {doctor.name} "
                    f"on {appt.start_dt.strftime('%d %b %Y')} was cancelled.\n\n— Hospital Appointment System"
                )
            except Exception:
                pass

    # Doctor Email
    if doctor.email:
        doctor_subject = f"Appointment Cancelled — {patient.name}"
        doctor_html = f"""
        <!DOCTYPE html>
        <html>
        <head><meta charset="utf-8"></head>
        <body style="font-family:Inter,Arial,sans-serif;background:#f8fafc;padding:0;margin:0;">
          <div style="max-width:560px;margin:32px auto;background:#fff;border-radius:16px;overflow:hidden;
                      box-shadow:0 8px 24px rgba(0,0,0,.08);">
            <div style="background:linear-gradient(90deg,#EF4444,#F87171);padding:28px 32px;">
              <h2 style="color:#fff;margin:0;">⚠️ Appointment Cancelled</h2>
              <p style="color:rgba(255,255,255,.9);margin:6px 0 0;">
                The appointment with <strong>{patient.name}</strong> has been cancelled.
              </p>
            </div>
            <div style="padding:28px 32px;">
              <p style="color:#374151;">Hi <strong>Dr. {doctor.name}</strong>,</p>
              <p style="color:#6b7280;line-height:1.7;">
                The appointment (Token: <code style="background:#f3f4f6;padding:2px 6px;border-radius:6px;">
                {appt.token_number}</code>) on
                <strong>{appt.start_dt.strftime('%d %b %Y at %H:%M')}</strong>
                was cancelled by <strong>{'the patient' if cancelled_by == 'patient' else 'you'}</strong>.
              </p>
              <p style="color:#9ca3af;font-size:.875rem;">
                The time slot has been freed up and is available for other bookings.
              </p>
            </div>
          </div>
        </body>
        </html>
        """
        try:
            msg = Message(subject=doctor_subject, recipients=[doctor.email], html=doctor_html)
            mail.send(msg)
        except Exception:
            try:
                send_email_plain(
                    doctor.email, doctor_subject,
                    f"Hi Dr. {doctor.name},\n\nThe appointment (Token: {appt.token_number}) with {patient.name} "
                    f"on {appt.start_dt.strftime('%d %b %Y')} was cancelled.\n\n— Hospital Appointment System"
                )
            except Exception:
                pass


def send_sms(to_phone: str, body: str):
    if TwilioClient is None:
        return
    sid   = os.getenv("TWILIO_SID")
    token = os.getenv("TWILIO_TOKEN")
    frm   = os.getenv("TWILIO_FROM")
    if not sid or not token or not frm or not to_phone:
        return
    TwilioClient(sid, token).messages.create(body=body, from_=frm, to=to_phone)


def notify_all(user: User, title: str, message: str, kind="info"):
    try:
        _notify_socket(user.id, {"kind": kind, "message": message})
    except Exception:
        pass
    try:
        send_email_plain(user.email, title, message)
    except Exception:
        pass
    try:
        if user.phone:
            send_sms(user.phone, message)
    except Exception:
        pass


def build_receipt_pdf(appt: "Appointment") -> bytes:
    """
    Generate appointment receipt PDF.
    If appointment is COMPLETED and has a prescription, include diagnosis + medications + advice.
    Also include consultation fee if set.
    """
    buf = io.BytesIO()
    c = pdf_canvas.Canvas(buf, pagesize=A4)
    w, h = A4

    # ── Header ────────────────────────────────────────────────────────────
    c.setFillColorRGB(0.427, 0.369, 0.945)      # brand purple
    c.rect(0, h - 70, w, 70, fill=True, stroke=False)
    c.setFillColorRGB(1, 1, 1)
    c.setFont("Helvetica-Bold", 18)
    c.drawString(40, h - 44, "Hospital Appointment Receipt")
    c.setFont("Helvetica", 10)
    c.drawString(40, h - 62, "Generated by Hospital Appointment System")

    c.setFillColorRGB(0.06, 0.09, 0.16)          # ink
    c.setFont("Helvetica", 12)
    y = h - 110

    def row(label, value, bold=False):
        nonlocal y
        c.setFont("Helvetica-Bold" if bold else "Helvetica-Bold", 10)
        c.drawString(40, y, f"{label}:")
        c.setFont("Helvetica", 10)
        c.drawString(180, y, str(value))
        y -= 20

    row("Token Number",  appt.token_number, bold=True)
    row("Appointment ID", appt.id)
    row("Date / Time",   appt.start_dt.strftime("%Y-%m-%d %H:%M"))
    row("Doctor",        f"{appt.doctor.name} ({appt.doctor.specialty or 'General'})")
    row("Patient",       appt.patient.name)
    row("Department",    appt.department.name)
    row("Room",          appt.room.name)
    row("Status",        appt.status)
    row("Reason",        appt.reason or "—")
    row("Booked At",     appt.created_at.strftime("%Y-%m-%d %H:%M"))

    # Consultation fee
    if appt.doctor.consultation_fee:
        row("Consultation Fee", f"₹{appt.doctor.consultation_fee:.0f}")

    # ── Prescription section (COMPLETED appointments) ─────────────────────
    if appt.status == "COMPLETED" and appt.prescription:
        pres = appt.prescription
        y -= 10
        c.setFillColorRGB(0.427, 0.369, 0.945)
        c.rect(30, y - 4, w - 60, 22, fill=True, stroke=False)
        c.setFillColorRGB(1, 1, 1)
        c.setFont("Helvetica-Bold", 11)
        c.drawString(40, y + 4, "PRESCRIPTION & FINAL DIAGNOSIS")
        c.setFillColorRGB(0.06, 0.09, 0.16)
        y -= 30

        def section(label, text):
            nonlocal y
            c.setFont("Helvetica-Bold", 10)
            c.drawString(40, y, label)
            y -= 16
            c.setFont("Helvetica", 9)
            # Wrap long text
            words = text.split()
            line = ""
            for word in words:
                test = (line + " " + word).strip()
                if c.stringWidth(test, "Helvetica", 9) < w - 100:
                    line = test
                else:
                    c.drawString(50, y, line)
                    y -= 14
                    line = word
            if line:
                c.drawString(50, y, line)
                y -= 18

        section("Diagnosis:", pres.diagnosis)
        section("Medications:", pres.medications)
        if pres.advice:
            section("Advice:", pres.advice)

    # ── Footer ────────────────────────────────────────────────────────────
    c.setFont("Helvetica-Oblique", 9)
    c.setFillColorRGB(0.4, 0.4, 0.4)
    c.drawString(40, 40, "Please arrive 10 minutes early and bring this receipt/token.")

    c.showPage()
    c.save()
    buf.seek(0)
    return buf.read()


def format_appt_message(appt: "Appointment", title_prefix="Appointment"):
    return (
        f"{title_prefix}\n"
        f"Token: {appt.token_number}\n"
        f"Doctor: {appt.doctor.name}\n"
        f"Patient: {appt.patient.name}\n"
        f"Time: {appt.start_dt:%Y-%m-%d %H:%M}\n"
        f"Department: {appt.department.name}\n"
        f"Room: {appt.room.name}\n"
        f"Status: {appt.status}\n"
    )


# ─────────────────────────────────────────
# Auth Routes
# ─────────────────────────────────────────
@app.route("/")
def home():
    if current_user.is_authenticated:
        if current_user.role == "admin":
            return redirect(url_for("admin_dashboard"))
        if current_user.role == "doctor":
            return redirect(url_for("doctor_dashboard"))
        return redirect(url_for("patient_dashboard"))
    return render_template("home.html")


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        role          = request.form.get("role", "").strip().lower()
        name          = request.form.get("name", "").strip()
        email         = request.form.get("email", "").strip().lower()
        pw            = request.form.get("password", "")
        phone         = request.form.get("phone", "").strip()
        specialty     = request.form.get("specialty", "").strip()
        qualification = request.form.get("qualification", "").strip()
        dept_id       = request.form.get("department_id")
        fee_str       = request.form.get("consultation_fee", "").strip()

        if role not in ("patient", "doctor"):
            flash("Role must be patient or doctor.", "danger")
            return redirect(url_for("register"))
        if not name or not email or not pw:
            flash("Name, email, and password are required.", "danger")
            return redirect(url_for("register"))
        if not EMAIL_REGEX.match(email):
            flash("Please enter a valid email address.", "danger")
            return redirect(url_for("register"))
        if User.query.filter_by(email=email).first():
            flash("Email already registered.", "danger")
            return redirect(url_for("register"))

        dept = None
        if role == "doctor":
            if dept_id:
                dept = db.session.get(Department, int(dept_id))
            if not dept:
                flash("Doctor must select a department.", "danger")
                return redirect(url_for("register"))

        fee = None
        if role == "doctor" and fee_str:
            try:
                fee = float(fee_str)
            except ValueError:
                pass

        u = User(
            role=role, name=name, email=email,
            phone=phone or None,
            specialty=specialty if role == "doctor" else None,
            qualification=qualification if role == "doctor" else None,
            department_id=dept.id if dept else None,
            consultation_fee=fee if role == "doctor" else None,
        )
        u.set_password(pw)
        db.session.add(u)
        db.session.commit()

        flash("Registration successful. Please login.", "success")
        return redirect(url_for("login"))

    depts = Department.query.order_by(Department.name.asc()).all()
    return render_template("register.html", depts=depts)


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        if email and EMAIL_REGEX.match(email):
            user = User.query.filter_by(email=email).first()
            if user:
                # Generate a simple reset token (in production use a signed token)
                token = secrets.token_urlsafe(32)
                reset_link = f"{APP_BASE_URL}/reset-password/{token}"
                try:
                    send_email_plain(
                        user.email,
                        "MediHub — Password Reset Request",
                        f"Hi {user.name},\n\nYou requested a password reset.\n"
                        f"Click the link below to reset your password:\n{reset_link}\n\n"
                        "If you did not request this, please ignore this email.\n\n— MediHub Team"
                    )
                except Exception:
                    pass
        # Always show the same message to prevent email enumeration
        flash("If an account with that email exists, a reset link has been sent.", "info")
        return redirect(url_for("forgot_password"))
    return render_template("forgot_password.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        pw    = request.form.get("password", "")

        if not email:
            flash("Email is required.", "danger")
            return redirect(url_for("login"))
        if not EMAIL_REGEX.match(email):
            flash("Please enter a valid email address.", "danger")
            return redirect(url_for("login"))

        u = User.query.filter_by(email=email).first()
        if not u or not u.check_password(pw):
            flash("Invalid email or password.", "danger")
            return redirect(url_for("login"))

        login_user(u)
        flash(f"Welcome, {u.name}!", "success")
        return redirect(url_for("home"))

    return render_template("login.html")


@app.route("/logout")
@login_required
def logout():
    logout_user()
    flash("Logged out.", "info")
    return redirect(url_for("login"))


# ─────────────────────────────────────────
# Settings (all roles)
# ─────────────────────────────────────────
@app.route("/settings", methods=["GET", "POST"])
@login_required
def settings():
    if request.method == "POST":
        name  = request.form.get("name", "").strip()
        phone = request.form.get("phone", "").strip()

        if not name:
            flash("Name cannot be empty.", "danger")
            return redirect(url_for("settings"))

        current_user.name  = name
        current_user.phone = phone or None

        if current_user.role == "doctor":
            specialty = request.form.get("specialty", "").strip()
            fee_str   = request.form.get("consultation_fee", "").strip()
            current_user.specialty = specialty or None
            if fee_str:
                try:
                    current_user.consultation_fee = float(fee_str)
                except ValueError:
                    pass
            else:
                current_user.consultation_fee = None

        db.session.commit()
        flash("Profile updated successfully.", "success")
        return redirect(url_for("settings"))

    return render_template("settings.html")


# ─────────────────────────────────────────
# Admin Panel
# ─────────────────────────────────────────
@app.route("/admin")
@login_required
def admin_dashboard():
    require_role("admin")
    doctors  = User.query.filter_by(role="doctor").order_by(User.name.asc()).all()
    patients = User.query.filter_by(role="patient").order_by(User.name.asc()).all()
    depts    = Department.query.order_by(Department.name.asc()).all()
    rooms    = ClinicRoom.query.order_by(ClinicRoom.name.asc()).all()

    total_booked      = Appointment.query.filter_by(status="BOOKED").count()
    total_completed   = Appointment.query.filter_by(status="COMPLETED").count()
    total_cancelled   = Appointment.query.filter_by(status="CANCELLED").count()
    total_appointments = Appointment.query.count()

    ratings_report = []
    for doc in doctors:
        ratings_report.append({
            "doctor":       doc,
            "completed":    Appointment.query.filter_by(doctor_id=doc.id, status="COMPLETED").count(),
            "avg_rating":   doc.avg_rating(),
            "review_count": doc.rating_count(),
        })

    return render_template(
        "admin_dashboard.html",
        doctors=doctors, patients=patients, depts=depts, rooms=rooms,
        total_booked=total_booked, total_completed=total_completed,
        total_cancelled=total_cancelled, total_appointments=total_appointments,
        ratings_report=ratings_report,
    )


@app.route("/admin/department/create", methods=["POST"])
@login_required
def admin_create_department():
    require_role("admin")
    name = request.form.get("name", "").strip()
    if not name:
        flash("Department name required.", "danger")
        return redirect(url_for("admin_dashboard"))
    if Department.query.filter_by(name=name).first():
        flash("Department already exists.", "warning")
        return redirect(url_for("admin_dashboard"))
    db.session.add(Department(name=name))
    db.session.commit()
    flash("Department created.", "success")
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/room/create", methods=["POST"])
@login_required
def admin_create_room():
    require_role("admin")
    name    = request.form.get("name", "").strip()
    dept_id = int(request.form.get("department_id", "0"))
    dept    = db.session.get(Department, dept_id)
    if not name or not dept:
        flash("Room name and valid department required.", "danger")
        return redirect(url_for("admin_dashboard"))
    if ClinicRoom.query.filter_by(name=name).first():
        flash("Room already exists.", "warning")
        return redirect(url_for("admin_dashboard"))
    db.session.add(ClinicRoom(name=name, department_id=dept_id))
    db.session.commit()
    flash("Room created.", "success")
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/user/<int:user_id>/delete", methods=["POST"])
@login_required
def admin_delete_user(user_id):
    require_role("admin")
    u = db.session.get(User, user_id)
    if not u or u.role == "admin":
        abort(404)
    db.session.delete(u)
    db.session.commit()
    flash("User deleted.", "info")
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/doctor/<int:doctor_id>/assign_department", methods=["POST"])
@login_required
def admin_assign_doctor_department(doctor_id):
    require_role("admin")
    d       = db.session.get(User, doctor_id)
    dept_id = int(request.form.get("department_id", "0"))
    dept    = db.session.get(Department, dept_id)
    if not d or d.role != "doctor" or not dept:
        abort(404)
    d.department_id = dept_id
    db.session.commit()
    flash("Doctor department updated.", "success")
    return redirect(url_for("admin_dashboard"))


# ─────────────────────────────────────────
# Patient Routes
# ─────────────────────────────────────────
@app.route("/patient/dashboard")
@login_required
def patient_dashboard():
    require_role("patient")
    now = datetime.now()
    # Use start of today so appointments booked for today remain visible all day
    today_start = datetime.combine(now.date(), time(0, 0, 0))
    upcoming = (
        Appointment.query
        .filter_by(patient_id=current_user.id, status="BOOKED")
        .filter(Appointment.start_dt >= today_start)
        .order_by(Appointment.start_dt.asc())
        .limit(4).all()
    )
    total_appts     = Appointment.query.filter_by(patient_id=current_user.id).count()
    completed_appts = Appointment.query.filter_by(patient_id=current_user.id, status="COMPLETED").count()
    medical_history = MedicalHistory.query.filter_by(patient_id=current_user.id).first()
    depts           = Department.query.order_by(Department.name.asc()).all()
    return render_template(
        "patient_dashboard.html",
        upcoming=upcoming, total_appts=total_appts,
        completed_appts=completed_appts, medical_history=medical_history,
        depts=depts,
    )


@app.route("/patient/departments")
@login_required
def patient_departments():
    require_role("patient")
    depts = Department.query.order_by(Department.name.asc()).all()
    return render_template("patient_departments.html", depts=depts)


@app.route("/patient/departments/<int:dept_id>/doctors")
@login_required
def patient_department_doctors(dept_id):
    require_role("patient")
    dept = db.session.get(Department, dept_id)
    if not dept:
        abort(404)
    doctors = User.query.filter_by(role="doctor", department_id=dept_id).order_by(User.name.asc()).all()
    return render_template("patient_dept_doctors.html", dept=dept, doctors=doctors)


@app.route("/patient/doctors/<int:doctor_id>/book", methods=["GET", "POST"])
@login_required
def book_appointment(doctor_id):
    require_role("patient")
    doctor = db.session.get(User, doctor_id)
    if not doctor or doctor.role != "doctor":
        abort(404)

    now = datetime.now()

    # Fetch the 20-min BookingSlots for this doctor (future, active parent window)
    booking_slots = (
        BookingSlot.query
        .join(AvailabilitySlot, BookingSlot.availability_slot_id == AvailabilitySlot.id)
        .filter(
            AvailabilitySlot.doctor_id == doctor_id,
            AvailabilitySlot.is_active == True,
            BookingSlot.end_dt > now,
        )
        .order_by(BookingSlot.start_dt.asc())
        .all()
    )

    avg_rating   = doctor.avg_rating()
    review_count = doctor.rating_count()

    if request.method == "POST":
        bs_id  = request.form.get("booking_slot_id")
        reason = request.form.get("reason", "").strip()

        if not bs_id:
            flash("Please select a time slot.", "danger")
            return redirect(url_for("book_appointment", doctor_id=doctor_id))

        # ── Race-condition guard: lock the BookingSlot row ─────────────────
        bslot = (
            BookingSlot.query
            .filter_by(id=int(bs_id))
            .with_for_update()
            .first()
        )
        if not bslot:
            flash("Invalid time slot.", "danger")
            return redirect(url_for("book_appointment", doctor_id=doctor_id))

        avail = db.session.get(AvailabilitySlot, bslot.availability_slot_id)
        if not avail or avail.doctor_id != doctor_id or not avail.is_active:
            flash("Invalid time slot.", "danger")
            return redirect(url_for("book_appointment", doctor_id=doctor_id))

        if bslot.is_booked:
            flash("That time slot was just booked. Please choose another.", "warning")
            return redirect(url_for("book_appointment", doctor_id=doctor_id))

        # ── Mark sub-slot booked + create appointment (atomic) ─────────────
        bslot.is_booked = True

        appt = Appointment(
            doctor_id=doctor_id,
            patient_id=current_user.id,
            slot_id=avail.id,
            booking_slot_id=bslot.id,
            start_dt=bslot.start_dt,
            end_dt=bslot.end_dt,
            reason=reason,
            status="BOOKED",
            token_number=generate_token("OP"),
            department_id=avail.department_id,
            room_id=avail.room_id,
        )
        db.session.add(appt)
        db.session.commit()

        msg = format_appt_message(appt, "Appointment BOOKED")
        notify_all(appt.patient, "Appointment Booked", msg, kind="success")
        notify_all(appt.doctor, "New Appointment", msg, kind="success")

        flash("Appointment booked successfully!", "success")
        return redirect(url_for("my_appointments"))

    return render_template(
        "book_appointment.html",
        doctor=doctor,
        booking_slots=booking_slots,
        avg_rating=avg_rating,
        review_count=review_count,
    )


@app.route("/patient/appointments")
@login_required
def my_appointments():
    require_role("patient")
    appts = (
        Appointment.query
        .filter_by(patient_id=current_user.id)
        .order_by(Appointment.start_dt.desc())
        .all()
    )
    return render_template("my_appointments.html", appts=appts, view_as="patient")


@app.route("/patient/appointments/<int:appt_id>/cancel", methods=["POST"])
@login_required
def patient_cancel(appt_id):
    require_role("patient")
    appt = db.session.get(Appointment, appt_id)
    if not appt or appt.patient_id != current_user.id:
        abort(404)
    if appt.status != "BOOKED":
        flash("Only BOOKED appointments can be cancelled.", "warning")
        return redirect(url_for("my_appointments"))

    appt.status = "CANCELLED"

    # ── Restore the 20-min sub-slot so another patient can book it ─────────
    if appt.booking_slot_id:
        bslot = db.session.get(BookingSlot, appt.booking_slot_id)
        if bslot:
            bslot.is_booked = False
    # Backward-compat: restore parent slot availability flag too
    elif appt.slot_id:
        pslot = db.session.get(AvailabilitySlot, appt.slot_id)
        if pslot and pslot.is_active:
            pslot.is_available = True

    db.session.commit()

    msg = format_appt_message(appt, "Appointment CANCELLED by Patient")
    notify_all(appt.patient, "Appointment Cancelled", msg, kind="warning")
    notify_all(appt.doctor,  "Appointment Cancelled", msg, kind="warning")
    
    send_cancellation_email(appt, cancelled_by="patient")

    flash("Appointment cancelled successfully.", "success")
    return redirect(url_for("my_appointments"))


@app.route("/patient/medical-history", methods=["GET", "POST"])
@login_required
def patient_medical_history():
    require_role("patient")
    history = MedicalHistory.query.filter_by(patient_id=current_user.id).first()

    if request.method == "POST":
        blood_group        = request.form.get("blood_group", "").strip()
        allergies          = request.form.get("allergies", "").strip()
        chronic_conditions = request.form.get("chronic_conditions", "").strip()
        notes              = request.form.get("notes", "").strip()

        if history:
            history.blood_group        = blood_group or None
            history.allergies          = allergies or None
            history.chronic_conditions = chronic_conditions or None
            history.notes              = notes or None
            history.updated_at         = datetime.utcnow()
        else:
            history = MedicalHistory(
                patient_id=current_user.id,
                blood_group=blood_group or None,
                allergies=allergies or None,
                chronic_conditions=chronic_conditions or None,
                notes=notes or None,
            )
            db.session.add(history)

        db.session.commit()
        flash("Medical history updated.", "success")
        return redirect(url_for("patient_medical_history"))

    return render_template("medical_history.html", history=history)


@app.route("/patient/diagnoses")
@login_required
def patient_diagnoses():
    require_role("patient")
    completed_appts = (
        Appointment.query
        .filter_by(patient_id=current_user.id, status="COMPLETED")
        .order_by(Appointment.start_dt.desc())
        .all()
    )
    diagnosed = [a for a in completed_appts if a.prescription]
    return render_template("patient_diagnoses.html", diagnosed=diagnosed)


@app.route("/appointments/<int:appt_id>/rate", methods=["GET", "POST"])
@login_required
def rate_doctor(appt_id):
    require_role("patient")
    appt = db.session.get(Appointment, appt_id)
    if not appt or appt.patient_id != current_user.id:
        abort(404)
    if appt.status != "COMPLETED":
        flash("You can only rate a completed appointment.", "warning")
        return redirect(url_for("my_appointments"))
    if appt.rating:
        flash("You have already rated this appointment.", "info")
        return redirect(url_for("my_appointments"))

    if request.method == "POST":
        try:
            rating_val = int(request.form.get("rating", "0"))
        except ValueError:
            rating_val = 0
        if rating_val < 1 or rating_val > 5:
            flash("Please select a rating between 1 and 5.", "danger")
            return redirect(url_for("rate_doctor", appt_id=appt_id))

        db.session.add(DoctorRating(
            appointment_id=appt.id,
            patient_id=current_user.id,
            doctor_id=appt.doctor_id,
            rating=rating_val,
            review=request.form.get("review", "").strip() or None,
        ))
        db.session.commit()
        flash("Thank you for your feedback!", "success")
        return redirect(url_for("my_appointments"))

    return render_template("rate_doctor.html", appt=appt)


# ─────────────────────────────────────────
# Doctor Routes
# ─────────────────────────────────────────
@app.route("/doctor/dashboard")
@login_required
def doctor_dashboard():
    require_role("doctor")
    now = datetime.now()
    # Use start of today so appointments for today remain visible all day
    today_start = datetime.combine(now.date(), time(0, 0, 0))
    upcoming = (
        Appointment.query
        .filter_by(doctor_id=current_user.id, status="BOOKED")
        .filter(Appointment.start_dt >= today_start)
        .order_by(Appointment.start_dt.asc())
        .all()
    )
    # Also fetch the doctor's future availability windows so they can see their schedule
    upcoming_slots = (
        AvailabilitySlot.query
        .filter_by(doctor_id=current_user.id, is_active=True)
        .filter(AvailabilitySlot.start_dt >= today_start)
        .order_by(AvailabilitySlot.start_dt.asc())
        .limit(5)
        .all()
    )
    # Attach sub-slot stats for each upcoming slot
    for s in upcoming_slots:
        total        = BookingSlot.query.filter_by(availability_slot_id=s.id).count()
        booked_count = BookingSlot.query.filter_by(availability_slot_id=s.id, is_booked=True).count()
        s._sub_total  = total
        s._sub_booked = booked_count
        s._sub_free   = total - booked_count
    total_appts     = Appointment.query.filter_by(doctor_id=current_user.id).count()
    completed_appts = Appointment.query.filter_by(doctor_id=current_user.id, status="COMPLETED").count()
    unique_patients = (
        db.session.query(Appointment.patient_id)
        .filter_by(doctor_id=current_user.id)
        .distinct()
        .count()
    )
    return render_template(
        "doctor_dashboard.html",
        upcoming=upcoming,
        upcoming_slots=upcoming_slots,
        total_appts=total_appts,
        completed_appts=completed_appts,
        avg_rating=current_user.avg_rating(),
        review_count=current_user.rating_count(),
        unique_patients=unique_patients,
    )


@app.route("/doctor/patients")
@login_required
def doctor_patients():
    """List all unique patients the doctor has ever had an appointment with."""
    require_role("doctor")
    # Distinct patient IDs for this doctor
    patient_ids = [
        row[0] for row in
        db.session.query(Appointment.patient_id)
        .filter_by(doctor_id=current_user.id)
        .distinct()
        .all()
    ]
    patients = User.query.filter(User.id.in_(patient_ids)).order_by(User.name.asc()).all()

    # Build per-patient stats
    patient_data = []
    for p in patients:
        appts = (
            Appointment.query
            .filter_by(doctor_id=current_user.id, patient_id=p.id)
            .order_by(Appointment.start_dt.desc())
            .all()
        )
        patient_data.append({
            "patient":     p,
            "appt_count":  len(appts),
            "last_visit":  appts[0].start_dt if appts else None,
            "completed":   sum(1 for a in appts if a.status == "COMPLETED"),
        })

    return render_template("doctor_patients.html", patient_data=patient_data)


@app.route("/doctor/patients/<int:patient_id>")
@login_required
def doctor_patient_detail(patient_id):
    """Full medical history + all appointments/prescriptions for a specific patient."""
    require_role("doctor")
    patient = db.session.get(User, patient_id)
    if not patient or patient.role != "patient":
        abort(404)

    # Confirm this doctor has actually treated the patient
    has_appt = Appointment.query.filter_by(
        doctor_id=current_user.id, patient_id=patient_id
    ).first()
    if not has_appt:
        abort(403)

    medical_history = MedicalHistory.query.filter_by(patient_id=patient_id).first()
    appts = (
        Appointment.query
        .filter_by(doctor_id=current_user.id, patient_id=patient_id)
        .order_by(Appointment.start_dt.desc())
        .all()
    )
    return render_template(
        "doctor_patient_detail.html",
        patient=patient,
        medical_history=medical_history,
        appts=appts,
    )


@app.route("/doctor/schedule", methods=["GET", "POST"])
@login_required
def doctor_schedule():
    require_role("doctor")
    depts = Department.query.order_by(Department.name.asc()).all()
    rooms = ClinicRoom.query.order_by(ClinicRoom.name.asc()).all()

    if request.method == "POST":
        d_str     = request.form.get("date")
        start_str = request.form.get("start_time")
        end_str   = request.form.get("end_time")
        dept_id   = int(request.form.get("department_id", "0"))
        room_id   = int(request.form.get("room_id", "0"))
        dept      = db.session.get(Department, dept_id)
        room      = db.session.get(ClinicRoom, room_id)

        if not d_str or not start_str or not end_str:
            flash("Date, start time and end time are required.", "danger")
            return redirect(url_for("doctor_schedule"))
        if not dept or not room or room.department_id != dept_id:
            flash("Select a valid department and a room belonging to it.", "danger")
            return redirect(url_for("doctor_schedule"))

        d        = datetime.strptime(d_str, "%Y-%m-%d").date()
        start_dt = datetime.combine(d, datetime.strptime(start_str, "%H:%M").time())
        end_dt   = datetime.combine(d, datetime.strptime(end_str,   "%H:%M").time())

        if end_dt <= start_dt:
            flash("End time must be after start time.", "danger")
            return redirect(url_for("doctor_schedule"))

        overlap_count = (
            AvailabilitySlot.query
            .filter_by(doctor_id=current_user.id, is_active=True)
            .filter(AvailabilitySlot.start_dt < end_dt, AvailabilitySlot.end_dt > start_dt)
            .count()
        )
        if overlap_count > 0:
            flash("This slot overlaps with an existing slot.", "danger")
            return redirect(url_for("doctor_schedule"))

        new_slot = AvailabilitySlot(
            doctor_id=current_user.id,
            start_dt=start_dt, end_dt=end_dt,
            is_active=True, is_available=True,
            department_id=dept_id, room_id=room_id,
        )
        db.session.add(new_slot)
        db.session.flush()   # get new_slot.id before commit

        # Auto-generate 20-min bookable sub-slots within this window
        n_created = generate_booking_slots(new_slot)
        db.session.commit()

        notify_all(current_user, "Slot Added",
                   f"New slot: {start_dt:%Y-%m-%d %H:%M} → {end_dt:%H:%M}", kind="success")
        flash(
            f"Schedule window added. {n_created} × {BOOKING_SLOT_MINUTES}-min "
            f"booking slot{'s' if n_created != 1 else ''} created automatically.",
            "success",
        )
        return redirect(url_for("doctor_schedule"))

    now = datetime.now()
    slots = (
        AvailabilitySlot.query
        .filter_by(doctor_id=current_user.id)
        .order_by(AvailabilitySlot.start_dt.desc())
        .all()
    )
    # Attach sub-slot stats for the template
    for s in slots:
        total        = BookingSlot.query.filter_by(availability_slot_id=s.id).count()
        booked_count = BookingSlot.query.filter_by(availability_slot_id=s.id, is_booked=True).count()
        s._sub_total  = total
        s._sub_booked = booked_count
        s._sub_free   = total - booked_count
    return render_template("doctor_schedule.html", slots=slots, now=now, depts=depts, rooms=rooms)


@app.route("/doctor/schedule/<int:slot_id>/disable", methods=["POST"])
@login_required
def disable_slot(slot_id):
    require_role("doctor")
    slot = db.session.get(AvailabilitySlot, slot_id)
    if not slot or slot.doctor_id != current_user.id:
        abort(404)
    slot.is_active = False
    db.session.commit()
    notify_all(current_user, "Slot Disabled", "Slot disabled successfully.", kind="warning")
    flash("Slot disabled.", "info")
    return redirect(url_for("doctor_schedule"))


@app.route("/doctor/appointments")
@login_required
def doctor_appointments():
    require_role("doctor")
    appts = (
        Appointment.query
        .filter_by(doctor_id=current_user.id)
        .order_by(Appointment.start_dt.desc())
        .all()
    )
    return render_template("my_appointments.html", appts=appts, view_as="doctor")


@app.route("/doctor/appointments/<int:appt_id>/status", methods=["POST"])
@login_required
def doctor_update_status(appt_id):
    require_role("doctor")
    appt = db.session.get(Appointment, appt_id)
    if not appt or appt.doctor_id != current_user.id:
        abort(404)

    new_status = request.form.get("status", "").strip().upper()
    if new_status not in ("BOOKED", "CANCELLED", "COMPLETED"):
        flash("Invalid status.", "danger")
        return redirect(url_for("doctor_appointments"))

    old_status = appt.status
    appt.status = new_status

    # If cancelling, free up the slot
    if new_status == "CANCELLED" and appt.slot_id:
        slot = db.session.get(AvailabilitySlot, appt.slot_id)
        if slot and slot.is_active:
            slot.is_available = True

    db.session.commit()

    msg = format_appt_message(appt, f"Appointment status updated to {new_status}")
    notify_all(appt.patient, "Appointment Status Updated", msg, kind="info")
    notify_all(appt.doctor,  "Appointment Status Updated", msg, kind="info")

    # ── Send rich completion/cancellation email via Flask-Mail ──────────────────────────
    if new_status == "COMPLETED" and old_status != "COMPLETED":
        send_completion_email(appt)
    elif new_status == "CANCELLED" and old_status != "CANCELLED":
        send_cancellation_email(appt, cancelled_by="doctor")

    flash("Status updated.", "success")
    return redirect(url_for("doctor_appointments"))


@app.route("/appointments/<int:appt_id>/prescription", methods=["GET", "POST"])
@login_required
def add_prescription(appt_id):
    require_role("doctor")
    appt = db.session.get(Appointment, appt_id)
    if not appt or appt.doctor_id != current_user.id:
        abort(404)
    if appt.status != "COMPLETED":
        flash("Prescription can only be added for completed appointments.", "warning")
        return redirect(url_for("doctor_appointments"))
    if appt.prescription:
        flash("Prescription already added.", "info")
        return redirect(url_for("doctor_appointments"))

    if request.method == "POST":
        diagnosis   = request.form.get("diagnosis", "").strip()
        medications = request.form.get("medications", "").strip()
        advice      = request.form.get("advice", "").strip()

        if not diagnosis or not medications:
            flash("Diagnosis and medications are required.", "danger")
            return redirect(url_for("add_prescription", appt_id=appt_id))

        db.session.add(Prescription(
            appointment_id=appt.id,
            diagnosis=diagnosis,
            medications=medications,
            advice=advice or None,
        ))
        db.session.commit()

        notify_all(
            appt.patient,
            "Prescription Ready",
            f"Dr. {appt.doctor.name} has added a prescription for your appointment "
            f"on {appt.start_dt:%Y-%m-%d}.",
            kind="success",
        )
        flash("Prescription saved successfully.", "success")
        return redirect(url_for("doctor_appointments"))

    return render_template("prescription_form.html", appt=appt)


@app.route("/doctor/calendar")
@login_required
def doctor_calendar():
    require_role("doctor")
    today      = date.today()
    week_start = today - timedelta(days=today.weekday())
    week_end   = week_start + timedelta(days=7)
    start_dt   = datetime.combine(week_start, time.min)
    end_dt     = datetime.combine(week_end,   time.min)

    slots = (
        AvailabilitySlot.query.filter_by(doctor_id=current_user.id)
        .filter(AvailabilitySlot.start_dt >= start_dt, AvailabilitySlot.start_dt < end_dt)
        .order_by(AvailabilitySlot.start_dt.asc()).all()
    )
    appts = (
        Appointment.query.filter_by(doctor_id=current_user.id)
        .filter(Appointment.start_dt >= start_dt, Appointment.start_dt < end_dt)
        .order_by(Appointment.start_dt.asc()).all()
    )
    return render_template(
        "doctor_calendar.html",
        week_start=week_start,
        week_end=week_start + timedelta(days=6),
        slots=slots, appts=appts,
    )


# ─────────────────────────────────────────
# Receipt PDF
# ─────────────────────────────────────────
@app.route("/appointments/<int:appt_id>/receipt.pdf")
@login_required
def appointment_receipt(appt_id):
    appt = db.session.get(Appointment, appt_id)
    if not appt:
        abort(404)
    if current_user.role == "patient" and appt.patient_id != current_user.id:
        abort(403)
    if current_user.role == "doctor" and appt.doctor_id != current_user.id:
        abort(403)

    pdf_bytes = build_receipt_pdf(appt)
    return send_file(
        io.BytesIO(pdf_bytes),
        mimetype="application/pdf",
        as_attachment=True,
        download_name=f"receipt_{appt.token_number}.pdf",
    )


# ─────────────────────────────────────────
# SocketIO events
# ─────────────────────────────────────────
@socketio.on("connect")
def on_connect():
    if current_user.is_authenticated:
        join_room(f"user_{current_user.id}")
        emit("notify", {"kind": "info", "message": "Connected to real-time notifications."})


@socketio.on("disconnect")
def on_disconnect():
    pass


# ─────────────────────────────────────────
# Run
# ─────────────────────────────────────────
if __name__ == "__main__":
    socketio.run(app, host="127.0.0.1", port=5000, debug=True, allow_unsafe_werkzeug=True)