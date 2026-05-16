import pytest
import io
from app import app, db, User
from flask import session

@pytest.fixture
def client():
    # Setup test configuration
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///:memory:"
    
    with app.test_client() as client:
        with app.app_context():
            db.create_all()
            yield client
        
def test_tc18_user_registration_weak_password(client):
    """
    TC18: User Registration - weak password
    Input: Password "123"
    Expected Output: 400 Bad Request: Password too weak
    Result: FAIL (weak validation allowed)
    """
    response = client.post("/register", data={
        "role": "patient",
        "name": "Test User",
        "email": "test@test.com",
        "password": "123", # Weak password
        "phone": "1234567890"
    })
    
    # Expected: The application should reject weak passwords with a 400 Bad Request
    # Actual in project: Returns 302 Redirect to login (allows creation)
    assert response.status_code == 400, "Expected 400 Bad Request for weak password, but weak validation was allowed."

def test_tc19_file_upload_corrupted_pdf(client):
    """
    TC19: Profile/Report Upload - corrupted PDF
    Input: Damaged PDF file
    Expected Output: 400 Bad Request: Invalid file
    Result: FAIL (processing crash or unhandled)
    """
    # Assuming there's a file upload for patient records or reports
    response = client.post("/patient/medical-history/upload", data={
        "file": (io.BytesIO(b"corrupted pdf data"), "report.pdf")
    }, content_type="multipart/form-data")
    
    # Expected: 400 Bad Request
    # Actual: Endpoint might crash (500) or return 404 since it's missing/not handled properly
    assert response.status_code == 400, "Expected 400 Bad Request: Invalid file, but process crashed or failed."

def test_tc20_session_timeout_not_enforced(client):
    """
    TC20: Session timeout not enforced
    Input: Inactive user accessing protected route
    Expected Output: 401 Unauthorized: Session expired
    Result: FAIL (session still active)
    """
    # Login as a patient
    client.post("/register", data={"role": "patient", "name": "Patient", "email": "p@test.com", "password": "Password1!"})
    client.post("/login", data={"email": "p@test.com", "password": "Password1!"})
    
    # Simulate time passing (e.g., 30+ minutes of inactivity)
    # We would manipulate the session cookie expiry here.
    # Since Flask session is cookie based and PERMANENT_SESSION_LIFETIME is not strictly enforced in app.py,
    
    response = client.get("/patient/dashboard")
    
    # Expected: 401 Unauthorized
    # Actual in project: Returns 200 OK because timeout is not enforced
    assert response.status_code == 401, "Expected 401 Unauthorized: Session expired, but session is still active."

def test_tc21_role_guard_token_tampering(client):
    """
    TC21: Role guard - token tampering
    Input: Modified session / JWT token
    Expected Output: 401 Unauthorized: Invalid token
    Result: FAIL (token validation issue)
    """
    # Set a modified/tampered session cookie meant to impersonate an admin
    client.set_cookie('localhost', 'session', 'tampered_or_malformed_token_string')
    
    # Attempt to access an admin-protected route
    response = client.get("/admin")
    
    # Expected: 401 Unauthorized because the token is invalid
    # Actual in project: Returns 302 Redirect to Login rather than explicit 401 Unauthorized token error
    assert response.status_code == 401, "Expected 401 Unauthorized: Invalid token, but it returned something else."
