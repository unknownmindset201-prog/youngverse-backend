import os
import hmac
import secrets
import hashlib
import smtplib
import ssl
from datetime import datetime, timedelta
from email.message import EmailMessage
from functools import wraps

from PIL import Image, UnidentifiedImageError
from flask import Blueprint, request, jsonify, session, current_app
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash
from sqlalchemy.exc import IntegrityError
from sqlalchemy import update

from .database import db
from .extensions import limiter
from .models import Student, Parent, ParentStudentLink, Batch, BatchEnrollment, PublicIdCounter, ParentLinkOTP


auth_bp = Blueprint("auth", __name__, url_prefix="/api/auth")


def send_parent_link_otp_email(parent, student, otp):
    # Email sending is disabled unless explicitly enabled.
    if os.environ.get("PARENT_LINK_EMAIL_ENABLED", "").lower() != "true":
        return False

    required = [
        "SMTP_SERVER", "SMTP_PORT", "SMTP_USERNAME",
        "SMTP_PASSWORD", "SMTP_FROM"
    ]

    if any(not os.environ.get(key) for key in required):
        return False

    message = EmailMessage()
    message["Subject"] = "YoungVerse AI - Parent Verification Code"
    message["From"] = os.environ["SMTP_FROM"]
    message["To"] = parent.email
    message.set_content(
        f"Hello {parent.name},\n\n"
        f"Your verification code for connecting a student account "
        f"to YoungVerse AI is: {otp}\n\n"
        f"This code expires in 5 minutes and can only be used once.\n"
        f"If you did not request this, please ignore this email.\n"
    )

    host = os.environ["SMTP_SERVER"]
    port = int(os.environ["SMTP_PORT"])
    context = ssl.create_default_context()

    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=context, timeout=15) as server:
            server.login(os.environ["SMTP_USERNAME"], os.environ["SMTP_PASSWORD"])
            server.send_message(message)
    else:
        with smtplib.SMTP(host, port, timeout=15) as server:
            server.ehlo()
            server.starttls(context=context)
            server.ehlo()
            server.login(os.environ["SMTP_USERNAME"], os.environ["SMTP_PASSWORD"])
            server.send_message(message)

    return True


def parent_otp_digest(parent_id, student_id, otp):
    secret = current_app.config["SECRET_KEY"]
    if isinstance(secret, str):
        secret = secret.encode("utf-8")

    payload = f"{parent_id}:{student_id}:{otp}".encode("utf-8")

    return hmac.new(secret, payload, hashlib.sha256).hexdigest()





def allocate_public_id(entity_type):
    prefixes = {
        "student": "YOU-AI-STU-",
        "parent": "YOU-AI-PAR-"
    }

    if entity_type not in prefixes:
        raise ValueError("Invalid public ID entity type")

    result = db.session.execute(
        update(PublicIdCounter)
        .where(PublicIdCounter.entity_type == entity_type)
        .values(last_value=PublicIdCounter.last_value + 1)
        .returning(PublicIdCounter.last_value)
    )

    number = result.scalar_one_or_none()

    if number is None:
        raise RuntimeError("Public ID counter is not initialized")

    return f"{prefixes[entity_type]}{number}"





# =====================================
# ALLOWED STUDENT CLASSES
# =====================================

ALLOWED_CLASSES = ["5th", "6th", "7th", "8th", "9th", "10th"]


# =====================================
# ADMIN PROTECTION
# =====================================

def admin_required(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        if session.get("role") != "admin":
            return jsonify({
                "success": False,
                "message": "Admin login required"
            }), 403
        return func(*args, **kwargs)
    return wrapper


# =====================================
# STUDENT PROTECTION
# =====================================

def student_required(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        if session.get("role") != "student":
            return jsonify({
                "success": False,
                "message": "Student login required"
            }), 403

        student = Student.query.get(session.get("student_id"))
        if not student or not student.is_active:
            session.clear()
            return jsonify({
                "success": False,
                "message": "Student account is inactive"
            }), 403

        return func(*args, **kwargs)
    return wrapper


# =====================================
# PARENT PROTECTION
# =====================================

def parent_required(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        if session.get("role") != "parent":
            return jsonify({
                "success": False,
                "message": "Parent login required."
            }), 403

        parent = Parent.query.get(session.get("parent_id"))
        if not parent or not parent.is_active:
            session.clear()
            return jsonify({
                "success": False,
                "message": "Parent account is inactive."
            }), 403

        return func(*args, **kwargs)
    return wrapper


# =====================================
# =====================================
# COMMON SESSION VERIFICATION
# =====================================

@auth_bp.route("/session", methods=["GET"])
def verify_session():
    role = session.get("role")

    if role == "admin":
        session.permanent = True
        return jsonify({
            "success": True,
            "authenticated": True,
            "role": "admin"
        }), 200

    if role == "student":
        student = Student.query.get(session.get("student_id"))

        if not student or not student.is_active:
            session.clear()
            return jsonify({
                "success": True,
                "authenticated": False
            }), 200

        session.permanent = True
        return jsonify({
            "success": True,
            "authenticated": True,
            "role": "student"
        }), 200

    if role == "parent":
        parent = Parent.query.get(session.get("parent_id"))

        if not parent or not parent.is_active:
            session.clear()
            return jsonify({
                "success": True,
                "authenticated": False
            }), 200

        session.permanent = True
        return jsonify({
            "success": True,
            "authenticated": True,
            "role": "parent"
        }), 200

    return jsonify({
        "success": True,
        "authenticated": False
    }), 200

# ADMIN LOGIN
# =====================================

@auth_bp.route("/login", methods=["POST"])
@limiter.limit("5 per minute")
def login():
    data = request.get_json(silent=True) or {}

    email = str(data.get("email", "")).strip().lower()
    password = data.get("password", "")

    admin_email = os.environ.get("ADMIN_EMAIL", "").strip().lower()
    admin_password = os.environ.get("ADMIN_PASSWORD", "")

    if not admin_email or not admin_password:
        return jsonify({
            "success": False,
            "message": "Admin credentials are not configured"
        }), 500

    email_valid = hmac.compare_digest(email, admin_email)
    password_valid = (
        isinstance(password, str)
        and hmac.compare_digest(password, admin_password)
    )

    if not email_valid or not password_valid:
        return jsonify({
            "success": False,
            "message": "Invalid email or password"
        }), 401

    session.clear()
    session["role"] = "admin"
    session.permanent = True

    return jsonify({
        "success": True,
        "message": "Admin login successful",
        "role": "admin",
        "redirect": "/admin/dashboard.html"
    })


# =====================================
# STUDENT REGISTRATION
# =====================================

@auth_bp.route("/student/register", methods=["POST"])
def student_register():
    data = request.get_json(silent=True) or {}

    name = str(data.get("name", "")).strip()
    email = str(data.get("email", "")).strip().lower()
    password = data.get("password", "")
    board = str(data.get("board", "PSEB")).strip().upper()
    class_name = str(data.get("class_name", "")).strip().lower()
    guardian_email = str(data.get("guardian_email", "")).strip().lower()
    guardian_phone = str(data.get("guardian_phone", "")).strip()

    if not name or not email or not password or not class_name or not guardian_email:
        return jsonify({
            "success": False,
            "message": "All fields are required"
        }), 400

    if len(name) > 120:
        return jsonify({
            "success": False,
            "message": "Name is too long"
        }), 400

    if (
        len(email) > 150 or "@" not in email
        or len(guardian_email) > 150 or "@" not in guardian_email
    ):
        return jsonify({
            "success": False,
            "message": "Enter a valid email address"
        }), 400

    if not isinstance(password, str) or len(password) < 8:
        return jsonify({
            "success": False,
            "message": "Password must be at least 8 characters"
        }), 400

    if guardian_phone and len(guardian_phone) > 20:
        return jsonify({
            "success": False,
            "message": "Guardian phone number is too long"
        }), 400

    if board != "PSEB":
        return jsonify({
            "success": False,
            "message": "Only PSEB board is supported"
        }), 400

    if class_name not in ALLOWED_CLASSES:
        return jsonify({
            "success": False,
            "message": "Only Classes 5th to 10th are allowed"
        }), 400

    if Student.query.filter_by(email=email).first():
        return jsonify({
            "success": False,
            "message": "This email is already registered"
        }), 409

    student = Student(
        name=name,
        email=email,
        password_hash=generate_password_hash(password),
        board="PSEB",
        class_name=class_name,
        guardian_email=guardian_email,
        guardian_phone=guardian_phone or None
    )

    try:
        student.public_student_id = allocate_public_id("student")
        db.session.add(student)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({
            "success": False,
            "message": "This email is already registered"
        }), 409
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Student registration failed")
        return jsonify({
            "success": False,
            "message": "Registration failed"
        }), 500

    return jsonify({
        "success": True,
        "message": "Registration successful",
        "student": student.to_dict(),
        "redirect": "/student-login.html"
    }), 201


# =====================================
# STUDENT LOGIN
# =====================================

@auth_bp.route("/student/login", methods=["POST"])
@limiter.limit("5 per minute")
def student_login():
    data = request.get_json(silent=True) or {}

    email = str(data.get("email", "")).strip().lower()
    password = data.get("password", "")

    if not email or not password:
        return jsonify({
            "success": False,
            "message": "Email and password are required"
        }), 400

    student = Student.query.filter_by(email=email).first()

    if not student or not check_password_hash(student.password_hash, password):
        return jsonify({
            "success": False,
            "message": "Invalid email or password"
        }), 401

    if not student.is_active:
        return jsonify({
            "success": False,
            "message": "Your account is inactive"
        }), 403

    session.clear()
    session["role"] = "student"
    session["student_id"] = student.id
    session.permanent = True

    return jsonify({
        "success": True,
        "message": "Student login successful",
        "role": "student",
        "student": student.to_dict(),
        "redirect": "/students/dashboard.html"
    })


# =====================================
# STUDENT PROFILE
# =====================================

@auth_bp.route("/student/me", methods=["GET"])
@student_required
def student_profile():
    student = Student.query.get(session["student_id"])

    return jsonify({
        "success": True,
        "authenticated": True,
        "role": "student",
        "student": student.to_dict()
    })


# =====================================
# STUDENT PROFILE PHOTO UPLOAD
# =====================================

@auth_bp.route("/student/profile-photo", methods=["POST"])
@student_required
def upload_profile_photo():
    student = Student.query.get(session["student_id"])

    if not student:
        return jsonify({
            "success": False,
            "message": "Student not found."
        }), 404

    if "photo" not in request.files:
        return jsonify({
            "success": False,
            "message": "Please select a photo."
        }), 400

    photo = request.files["photo"]

    if not photo.filename or "." not in photo.filename:
        return jsonify({
            "success": False,
            "message": "Invalid file."
        }), 400

    extension = photo.filename.rsplit(".", 1)[-1].lower()
    expected_formats = {
        "jpg": "JPEG",
        "jpeg": "JPEG",
        "png": "PNG",
        "webp": "WEBP"
    }

    if extension not in expected_formats:
        return jsonify({
            "success": False,
            "message": "Only JPG, PNG and WEBP allowed."
        }), 400

    photo_data = photo.stream.read(5 * 1024 * 1024 + 1)
    if len(photo_data) > 5 * 1024 * 1024:
        return jsonify({
            "success": False,
            "message": "Photo must be smaller than 5 MB."
        }), 413

    photo.stream.seek(0)

    try:
        with Image.open(photo.stream) as image:
            actual_format = image.format
            image.verify()

        if actual_format != expected_formats[extension]:
            return jsonify({
                "success": False,
                "message": "Image format does not match file extension."
            }), 400

    except (UnidentifiedImageError, OSError, ValueError):
        return jsonify({
            "success": False,
            "message": "Invalid image file."
        }), 400

    photo.stream.seek(0)

    upload_folder = os.path.join(
        current_app.static_folder,
        "uploads",
        "profile_photos"
    )
    os.makedirs(upload_folder, exist_ok=True)

    filename = secure_filename(f"student_{student.id}.{extension}")
    photo_path = os.path.join(upload_folder, filename)
    photo.save(photo_path)

    student.profile_photo = f"/static/uploads/profile_photos/{filename}"

    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Profile photo update failed")
        return jsonify({
            "success": False,
            "message": "Could not save profile photo."
        }), 500

    return jsonify({
        "success": True,
        "message": "Profile photo uploaded successfully.",
        "profile_photo": student.profile_photo
    }), 200


# =====================================
# STUDENT LOGOUT
# =====================================

@auth_bp.route("/student/logout", methods=["POST"])
def student_logout():
    if session.get("role") == "student":
        session.clear()

    return jsonify({
        "success": True,
        "message": "Student logout successful"
    })


# =====================================
# ADMIN LOGOUT
# =====================================

@auth_bp.route("/logout", methods=["POST"])
def logout():
    if session.get("role") == "admin":
        session.clear()

    return jsonify({
        "success": True,
        "message": "Logout successful"
    })


# =====================================
# CURRENT USER
# =====================================

@auth_bp.route("/me", methods=["GET"])
def current_user():
    role = session.get("role")

    if role == "student":
        student = Student.query.get(session.get("student_id"))
        if student and student.is_active:
            return jsonify({
                "authenticated": True,
                "role": "student",
                "student": student.to_dict()
            })

        session.clear()
        return jsonify({
            "authenticated": False,
            "role": None
        }), 401

    if role == "parent":
        parent = Parent.query.get(session.get("parent_id"))
        if parent and parent.is_active:
            return jsonify({
                "authenticated": True,
                "role": "parent",
                "parent": parent.to_dict()
            })

        session.clear()
        return jsonify({
            "authenticated": False,
            "role": None
        }), 401

    return jsonify({
        "authenticated": role == "admin",
        "role": role
    })


# =====================================
# PARENT REGISTRATION
# =====================================

@auth_bp.route("/parent/register", methods=["POST"])
def parent_register():
    data = request.get_json(silent=True) or {}

    name = str(data.get("name", "")).strip()
    email = str(data.get("email", "")).strip().lower()
    password = data.get("password", "")
    phone = str(data.get("phone", "")).strip()

    if not name or not email or not password:
        return jsonify({
            "success": False,
            "message": "Name, email and password are required."
        }), 400

    if len(name) > 120 or len(email) > 150:
        return jsonify({
            "success": False,
            "message": "Name or email is too long."
        }), 400

    if "@" not in email or not isinstance(password, str) or len(password) < 8:
        return jsonify({
            "success": False,
            "message": "Enter a valid email and password of at least 8 characters."
        }), 400

    if phone and len(phone) > 20:
        return jsonify({
            "success": False,
            "message": "Phone number is too long."
        }), 400

    if Parent.query.filter_by(email=email).first():
        return jsonify({
            "success": False,
            "message": "This email is already registered."
        }), 409

    parent = Parent(
        name=name,
        email=email,
        password_hash=generate_password_hash(password),
        phone=phone or None
    )

    try:
        parent.public_parent_id = allocate_public_id("parent")
        db.session.add(parent)
        db.session.commit()

        return jsonify({
            "success": True,
            "message": "Parent registration successful.",
            "parent": parent.to_dict()
        }), 201

    except IntegrityError:
        db.session.rollback()
        return jsonify({
            "success": False,
            "message": "This email is already registered."
        }), 409

    except Exception:
        db.session.rollback()
        current_app.logger.exception("Parent registration failed")
        return jsonify({
            "success": False,
            "message": "Registration failed."
        }), 500


# =====================================
# PARENT LOGIN
# =====================================

@auth_bp.route("/parent/login", methods=["POST"])
@limiter.limit("5 per minute")
def parent_login():
    data = request.get_json(silent=True) or {}

    email = str(data.get("email", "")).strip().lower()
    password = data.get("password", "")

    if not email or not password:
        return jsonify({
            "success": False,
            "message": "Email and password are required."
        }), 400

    parent = Parent.query.filter_by(email=email).first()

    if not parent or not check_password_hash(parent.password_hash, password):
        return jsonify({
            "success": False,
            "message": "Invalid email or password."
        }), 401

    if not parent.is_active:
        return jsonify({
            "success": False,
            "message": "Parent account is inactive."
        }), 403

    session.clear()
    session["role"] = "parent"
    session["parent_id"] = parent.id
    session.permanent = True

    return jsonify({
        "success": True,
        "message": "Parent login successful.",
        "role": "parent",
        "parent": parent.to_dict(),
        "redirect": "/parent/dashboard.html"
    })


# =====================================
# PARENT PROFILE
# =====================================

@auth_bp.route("/parent/me", methods=["GET"])
@parent_required
def parent_profile():
    parent = Parent.query.get(session["parent_id"])

    return jsonify({
        "success": True,
        "authenticated": True,
        "role": "parent",
        "parent": parent.to_dict()
    })


# =====================================
# STUDENT PARENT LINK CODE - DEPRECATED

@auth_bp.route("/student/parent-link-code", methods=["GET"])
@student_required
def get_parent_link_code():
    return jsonify({
        "success": False,
        "message": "The old linking-code system is no longer available."
    }), 410


# PARENT - OLD LINK ROUTE DEPRECATED

@auth_bp.route("/parent/link-student", methods=["POST"])
@parent_required
def link_student():
    return jsonify({
        "success": False,
        "message": "Please use the new email verification process."
    }), 410


# PARENT - REQUEST LINK OTP

@auth_bp.route("/parent/request-link-otp", methods=["POST"])
@parent_required
@limiter.limit("3 per hour", key_func=lambda: f"parent-otp:{session.get('parent_id')}")
def request_parent_link_otp():
    data = request.get_json(silent=True) or {}
    student_email = str(data.get("student_email", "")).strip().lower()

    if not student_email or len(student_email) > 150 or "@" not in student_email:
        return jsonify({
            "success": False,
            "message": "Enter a valid student email address."
        }), 400

    parent = Parent.query.get(session.get("parent_id"))

    if not parent or not parent.is_active:
        return jsonify({
            "success": False,
            "message": "Parent account is unavailable."
        }), 403

    student = Student.query.filter_by(
        email=student_email,
        is_active=True
    ).first()

    # Generic response prevents account/guardian enumeration.
    if (
        not student
        or not student.guardian_email
        or not hmac.compare_digest(
            parent.email.lower(),
            student.guardian_email.lower()
        )
    ):
        return jsonify({
            "success": False,
            "message": "Unable to verify this student-parent connection."
        }), 404

    existing = ParentStudentLink.query.filter_by(
        parent_id=parent.id,
        student_id=student.id
    ).first()

    if existing:
        return jsonify({
            "success": False,
            "message": "This student is already linked."
        }), 409

    # Do not create or store an OTP unless email delivery is configured.
    if os.environ.get("PARENT_LINK_EMAIL_ENABLED", "").lower() != "true":
        return jsonify({
            "success": False,
            "message": "Parent verification email service is not enabled yet."
        }), 503

    now = datetime.utcnow()
    otp = f"{secrets.randbelow(1000000):06d}"

    try:
        # Serialize OTP requests for the same student on databases
        # that support row-level locking (including PostgreSQL).
        locked_student = (
            Student.query
            .filter_by(id=student.id, is_active=True)
            .with_for_update()
            .populate_existing()
            .first()
        )

        if (
            not locked_student
            or not locked_student.guardian_email
            or not hmac.compare_digest(
                parent.email.lower(),
                locked_student.guardian_email.lower()
            )
        ):
            db.session.rollback()
            return jsonify({
                "success": False,
                "message": "Unable to verify this student-parent connection."
            }), 404

        student = locked_student

        # Recheck the link after acquiring the student row lock.
        existing = ParentStudentLink.query.filter_by(
            parent_id=parent.id,
            student_id=student.id
        ).first()

        if existing:
            db.session.rollback()
            return jsonify({
                "success": False,
                "message": "This student is already linked."
            }), 409

        # Invalidate previous unused codes for this pair.
        ParentLinkOTP.query.filter_by(
            parent_id=parent.id,
            student_id=student.id,
            consumed_at=None
        ).update(
            {"consumed_at": now},
            synchronize_session=False
        )

        record = ParentLinkOTP(
            parent_id=parent.id,
            student_id=student.id,
            otp_hash=parent_otp_digest(parent.id, student.id, otp),
            expires_at=now + timedelta(minutes=5),
            attempts=0
        )

        db.session.add(record)
        db.session.commit()

        try:
            delivered = send_parent_link_otp_email(parent, student, otp)
        except Exception:
            current_app.logger.exception("Parent verification email delivery failed")
            delivered = False

        if not delivered:
            record.consumed_at = datetime.utcnow()
            db.session.commit()

            return jsonify({
                "success": False,
                "message": "Verification email could not be sent."
            }), 503

        return jsonify({
            "success": True,
            "message": "Verification code sent to your registered email."
        }), 200

    except Exception:
        db.session.rollback()
        current_app.logger.exception("Parent OTP request failed")
        return jsonify({
            "success": False,
            "message": "Unable to process verification request."
        }), 500


# PARENT - VERIFY LINK OTP

@auth_bp.route("/parent/verify-link-otp", methods=["POST"])
@parent_required
@limiter.limit("10 per hour")
def verify_parent_link_otp():
    data = request.get_json(silent=True) or {}

    student_email = str(data.get("student_email", "")).strip().lower()
    otp = str(data.get("otp", "")).strip()

    if (
        not student_email
        or len(student_email) > 150
        or len(otp) != 6
        or not otp.isdigit()
    ):
        return jsonify({
            "success": False,
            "message": "Enter the student email and 6-digit verification code."
        }), 400

    parent = Parent.query.get(session.get("parent_id"))
    student = Student.query.filter_by(
        email=student_email,
        is_active=True
    ).first()

    if (
        not parent or not parent.is_active
        or not student or not student.guardian_email
        or not hmac.compare_digest(
            parent.email.lower(),
            student.guardian_email.lower()
        )
    ):
        return jsonify({
            "success": False,
            "message": "Verification failed. Please request a new code."
        }), 400

    record = ParentLinkOTP.query.filter_by(
        parent_id=parent.id,
        student_id=student.id,
        consumed_at=None
    ).order_by(ParentLinkOTP.created_at.desc()).first()

    now = datetime.utcnow()

    if not record:
        return jsonify({
            "success": False,
            "message": "Verification code is invalid or expired."
        }), 400

    if record.expires_at <= now or record.attempts >= 5:
        db.session.execute(
            update(ParentLinkOTP)
            .where(
                ParentLinkOTP.id == record.id,
                ParentLinkOTP.consumed_at.is_(None)
            )
            .values(consumed_at=now)
        )
        db.session.commit()

        return jsonify({
            "success": False,
            "message": "Verification code is invalid or expired."
        }), 400

    expected_hash = parent_otp_digest(parent.id, student.id, otp)

    try:
        # Atomic conditional consume: only one request can succeed.
        consumed = db.session.execute(
            update(ParentLinkOTP)
            .where(
                ParentLinkOTP.id == record.id,
                ParentLinkOTP.parent_id == parent.id,
                ParentLinkOTP.student_id == student.id,
                ParentLinkOTP.consumed_at.is_(None),
                ParentLinkOTP.expires_at > now,
                ParentLinkOTP.attempts < 5,
                ParentLinkOTP.otp_hash == expected_hash
            )
            .values(
                consumed_at=now,
                attempts=ParentLinkOTP.attempts + 1
            )
        )

        if consumed.rowcount != 1:
            # Count wrong attempts atomically; consume after attempt five.
            failed = db.session.execute(
                update(ParentLinkOTP)
                .where(
                    ParentLinkOTP.id == record.id,
                    ParentLinkOTP.consumed_at.is_(None),
                    ParentLinkOTP.expires_at > now,
                    ParentLinkOTP.attempts < 5,
                    ParentLinkOTP.otp_hash != expected_hash
                )
                .values(attempts=ParentLinkOTP.attempts + 1)
            )

            if failed.rowcount == 1:
                attempts = db.session.query(
                    ParentLinkOTP.attempts
                ).filter_by(id=record.id).scalar()

                if attempts >= 5:
                    db.session.execute(
                        update(ParentLinkOTP)
                        .where(
                            ParentLinkOTP.id == record.id,
                            ParentLinkOTP.consumed_at.is_(None)
                        )
                        .values(consumed_at=now)
                    )

            db.session.commit()

            return jsonify({
                "success": False,
                "message": "Verification code is invalid or expired."
                if failed.rowcount != 1
                else "Incorrect verification code."
            }), 400

        existing = ParentStudentLink.query.filter_by(
            parent_id=parent.id,
            student_id=student.id
        ).first()

        if existing:
            db.session.commit()
            return jsonify({
                "success": False,
                "message": "This student is already linked."
            }), 409

        db.session.add(ParentStudentLink(
            parent_id=parent.id,
            student_id=student.id
        ))

        db.session.commit()

        return jsonify({
            "success": True,
            "message": "Student linked successfully.",
            "student_public_id": student.public_student_id
        }), 201

    except IntegrityError:
        db.session.rollback()
        return jsonify({
            "success": False,
            "message": "This student is already linked."
        }), 409

    except Exception:
        db.session.rollback()
        current_app.logger.exception("Parent OTP verification failed")
        return jsonify({
            "success": False,
            "message": "Unable to complete student linking."
        }), 500


# PARENT - CHILDREN LIST
# =====================================

@auth_bp.route("/parent/children", methods=["GET"])
@parent_required
def get_parent_children():
    links = ParentStudentLink.query.filter_by(
        parent_id=session["parent_id"]
    ).all()

    children = []

    for link in links:
        student = link.student

        if student and student.is_active:
            children.append({
                "id": student.id,
                "public_student_id": student.public_student_id,
                "name": student.name,
                "email": student.email,
                "class_name": student.class_name,
                "board": student.board,
                "profile_photo": student.profile_photo
            })

    return jsonify({
        "success": True,
        "children": children,
        "total_children": len(children)
    }), 200


# =====================================
# PARENT - CHILD BATCH DETAILS
# =====================================

@auth_bp.route("/parent/batches", methods=["GET"])
@parent_required
def get_parent_batches():

    # Logged-in parent de linked children
    links = ParentStudentLink.query.filter_by(
        parent_id=session["parent_id"]
    ).all()

    student_ids = [
        link.student.id
        for link in links
        if link.student and link.student.is_active
    ]

    if not student_ids:
        return jsonify({
            "success": True,
            "batches": [],
            "total_batches": 0
        }), 200

    # Sirf linked children de enrollments
    enrollments = BatchEnrollment.query.filter(
        BatchEnrollment.student_id.in_(student_ids)
    ).all()

    batches = []

    for enrollment in enrollments:

        batch = enrollment.batch

        if not batch:
            continue

        student = enrollment.student

        batches.append({
            "enrollment_id": enrollment.id,
            "student_id": enrollment.student_id,
            "student_name": student.name if student else None,

            "batch_id": batch.id,
            "title": batch.title,
            "description": batch.description,
            "board": batch.board,
            "class_name": batch.class_name,
            "subject": batch.subject,
            "teacher_name": batch.teacher_name,
            "fees": batch.fees,
            "schedule": batch.schedule,
            "start_date": (
                batch.start_date.isoformat()
                if batch.start_date else None
            ),
            "end_date": (
                batch.end_date.isoformat()
                if batch.end_date else None
            ),

            "enrollment_status": enrollment.status,
            "enrollment_date": (
                enrollment.created_at.isoformat()
                if enrollment.created_at else None
            )
        })

    return jsonify({
        "success": True,
        "batches": batches,
        "total_batches": len(batches)
    }), 200

# =====================================

# PARENT LOGOUT
# =====================================

@auth_bp.route("/parent/logout", methods=["POST"])
@parent_required
def parent_logout():
    session.clear()

    return jsonify({
        "success": True,
        "message": "Parent logged out successfully."
    }), 200
