"""Driver blueprint"""
from flask import Blueprint, render_template, redirect, url_for, flash, request
from flask_login import login_required, current_user
from functools import wraps
from datetime import datetime

from app.models import db, Booking, Driver, BookingStatusEvent
from app.services.notifications import push_notification

driver_bp = Blueprint("driver", __name__)

def driver_required(f):
    @wraps(f)
    @login_required
    def decorated(*args, **kwargs):
        if current_user.role != "driver":
            flash("Access denied.", "error")
            return redirect(url_for("auth.login"))
        return f(*args, **kwargs)
    return decorated

@driver_bp.route("/")
@driver_required
def dashboard():
    from app.services.v19_adapter import driver_to_v19, booking_to_v19
    driver   = Driver.query.filter_by(user_id=current_user.id).first_or_404()
    active   = driver.bookings.filter(
                Booking.status.in_(["Driver Assigned","Collected","In Transit","Confirmed"])).all()
    completed = driver.bookings.filter_by(status="Delivered").count()
    return render_template("driver/dashboard.html",
        driver=driver_to_v19(driver),
        bookings=[booking_to_v19(b) for b in active],
        active_bookings=active, completed=completed)

@driver_bp.route("/bookings/<ref>/update", methods=["POST"])
@driver_required
def update_status(ref):
    driver  = Driver.query.filter_by(user_id=current_user.id).first_or_404()
    booking = Booking.query.filter_by(ref=ref, driver_id=driver.id).first_or_404()
    new_status = request.form.get("status")
    note       = request.form.get("note","")
    valid      = ["Collected","In Transit","Approaching Destination","Delivered"]
    if new_status in valid:
        booking.status = new_status
        if new_status == "Delivered":
            booking.delivered_at = datetime.utcnow()
            booking.pod_signed   = True
            driver.total_trips  += 1
        event = BookingStatusEvent(booking_id=booking.id, status=new_status,
                                    note=note, actor=current_user.full_name)
        db.session.add(event)
        push_notification(booking.shipper.user_id, f"Shipment update — {booking.ref}",
                          f"Your shipment status: {new_status}",
                          type="info", ref_type="booking", ref_id=booking.ref)
        db.session.commit()
        flash(f"Status updated to {new_status}.", "success")
    return redirect(url_for("driver.dashboard"))


@driver_bp.route("/booking/<ref>")
@driver_required
def booking_detail(ref):
    from app.services.v19_adapter import booking_to_v19
    driver  = Driver.query.filter_by(user_id=current_user.id).first_or_404()
    booking = Booking.query.filter_by(ref=ref, driver_id=driver.id).first_or_404()
    return render_template("driver/booking_detail.html", title=booking.ref,
        booking=booking_to_v19(booking), driver=driver)


@driver_bp.route("/profile")
@driver_required
def profile():
    from app.services.v19_adapter import driver_to_v19
    driver = Driver.query.filter_by(user_id=current_user.id).first_or_404()
    return render_template("driver/profile.html", title="My profile", driver=driver_to_v19(driver))


@driver_bp.route("/chat")
@driver_required
def chat():
    from app.models import ChatMessage
    driver = Driver.query.filter_by(user_id=current_user.id).first_or_404()
    messages = ChatMessage.query.filter_by(driver_id=driver.id).order_by(ChatMessage.created_at).all()
    # mark supplier→driver messages read
    ChatMessage.query.filter_by(driver_id=driver.id, sender_role="supplier", is_read=False)\
        .update({"is_read": True})
    db.session.commit()
    return render_template("driver/chat.html", title="Chat with dispatcher", driver=driver, messages=messages)


@driver_bp.route("/chat/send", methods=["POST"])
@driver_required
def chat_send():
    from app.models import ChatMessage
    driver = Driver.query.filter_by(user_id=current_user.id).first_or_404()
    text = request.form.get("text", "").strip()
    issue_type = request.form.get("issue_type", "").strip() or None
    if text:
        db.session.add(ChatMessage(supplier_id=driver.supplier_id, driver_id=driver.id,
                                    sender_role="driver", text=text, issue_type=issue_type))
        db.session.commit()
        push_notification(driver.supplier.user_id,
            f"Message from {driver.name}" + (f" [{issue_type}]" if issue_type else ""), text,
            type="warning" if issue_type else "info", ref_type="driver_chat", ref_id=str(driver.id))
    return redirect(url_for("driver.chat"))
