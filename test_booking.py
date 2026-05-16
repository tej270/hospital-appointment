import os
import sys
from datetime import datetime, timedelta

# Mock env vars
os.environ["SMTP_HOST"] = "localhost"

# Create absolute path
base_dir = r"c:\Users\tejas\OneDrive\Desktop\hospital appointment modified code (final)\hospital appointment"
sys.path.insert(0, base_dir)

from app import app, db, User, Department, ClinicRoom, AvailabilitySlot, BookingSlot, Appointment

with app.app_context():
    db.create_all()
    
    # 1. Create a doctor and patient
    dept = Department.query.first()
    if not dept:
        dept = Department(name="Cardiology")
        db.session.add(dept)
        db.session.commit()
        
    room = ClinicRoom.query.first()
    if not room:
        room = ClinicRoom(name="Room 1", department_id=dept.id)
        db.session.add(room)
        db.session.commit()
    
    doc = User.query.filter_by(role="doctor").first()
    if not doc:
        doc = User(role="doctor", name="Test Doc", email="doc@test.com", password_hash="123", department_id=dept.id)
        db.session.add(doc)
        db.session.commit()
        
    pat = User.query.filter_by(role="patient").first()
    if not pat:
        pat = User(role="patient", name="Test Pat", email="pat@test.com", password_hash="123")
        db.session.add(pat)
        db.session.commit()
        
    # 2. Add availability slot
    now = datetime.now()
    start_dt = now + timedelta(hours=1)
    end_dt = now + timedelta(hours=2)
    
    slot = AvailabilitySlot(
        doctor_id=doc.id,
        start_dt=start_dt, end_dt=end_dt,
        is_active=True, is_available=True,
        department_id=dept.id, room_id=room.id
    )
    db.session.add(slot)
    db.session.commit()
    
    # generate booking slots
    from app import generate_booking_slots
    generate_booking_slots(slot)
    db.session.commit()
    
    # 3. Book appointment
    bslot = BookingSlot.query.filter_by(availability_slot_id=slot.id).first()
    bslot.is_booked = True
    appt = Appointment(
        doctor_id=doc.id,
        patient_id=pat.id,
        slot_id=slot.id,
        booking_slot_id=bslot.id,
        start_dt=bslot.start_dt,
        end_dt=bslot.end_dt,
        reason="Test reason",
        status="BOOKED",
        token_number="TEST1234",
        department_id=dept.id,
        room_id=room.id,
    )
    db.session.add(appt)
    db.session.commit()
    
    # 4. Check doctor dashboard upcoming appointments
    upcoming = (
        Appointment.query
        .filter_by(doctor_id=doc.id, status="BOOKED")
        .filter(Appointment.end_dt >= datetime.now())
        .order_by(Appointment.start_dt.asc())
        .all()
    )
    
    print(f"DEBUG: Found {len(upcoming)} upcoming appointments for doctor {doc.name}")
    for a in upcoming:
        print(f" - Appt: token={a.token_number}, start={a.start_dt}, end={a.end_dt}")
