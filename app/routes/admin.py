"""
Admin blueprint — platform oversight, approvals, analytics, user management.
"""
from flask import Blueprint, render_template, redirect, url_for, flash, request, jsonify, send_file
from flask_login import login_required, current_user
from functools import wraps
from datetime import datetime, date, timedelta
import io, csv

from app.models import (db, User, Booking, Quote, SupplierProfile, ShipperProfile,
                         Driver, Vehicle, Invoice, PurchaseOrder,
                         Notification, AuditLog, SupplierScoreHistory,
                         ComplianceDocument, DocumentRequest, Payout, AdminAccount,
                         PlatformSettings, AISettings, Complaint, ComplaintMessage)
from app.services.notifications import push_notification
from app.services.v19_adapter import booking_to_v19, supplier_to_v19
from app.services.audit import log_action

admin_bp = Blueprint("admin", __name__)


def admin_required(f):
    @wraps(f)
    @login_required
    def decorated(*args, **kwargs):
        if current_user.role != "admin":
            flash("Access denied.", "error")
            return redirect(url_for("auth.login"))
        return f(*args, **kwargs)
    return decorated


# ── Dashboard ─────────────────────────────────────────────────────────────────

@admin_bp.route("/")
@admin_required
def dashboard():
    total_bookings  = Booking.query.count()
    active          = Booking.query.filter(
                        Booking.status.in_(["Confirmed","Driver Assigned","Collected","In Transit"])).count()
    delivered_today = Booking.query.filter(
                        Booking.status=="Delivered",
                        db.func.date(Booking.delivered_at)==date.today()).count()
    pending_approval= SupplierProfile.query.filter_by(status="Under Review").count()
    total_suppliers = SupplierProfile.query.filter_by(status="Active").count()
    total_shippers  = ShipperProfile.query.count()
    platform_revenue= db.session.query(db.func.sum(Booking.platform_fee)).scalar() or 0
    recent_bookings = Booking.query.order_by(Booking.created_at.desc()).limit(10).all()
    recent_logs     = AuditLog.query.order_by(AuditLog.created_at.desc()).limit(15).all()

    # Build v19 notification console items
    from app.models import Notification, User as _User
    admin_notifs = []
    for log in recent_logs[:5]:
        u = _User.query.get(log.user_id) if log.user_id else None
        admin_notifs.append({
            "title": f"{log.action} — {log.entity_id or ''}",
            "detail": log.detail or "",
            "audience": log.entity_type or "System",
            "channel": "Platform",
            "time": log.created_at.strftime("%H:%M") if log.created_at else "",
        })
    return render_template("admin/dashboard.html",
        title="Platform Overview",
        total_bookings=total_bookings, active=active,
        delivered_today=delivered_today, pending_approval=pending_approval,
        total_suppliers=total_suppliers, total_shippers=total_shippers,
        platform_revenue=platform_revenue,
        recent_bookings=[booking_to_v19(b) for b in recent_bookings],
        recent_logs=recent_logs,
        notifications=admin_notifs)


# ── Bookings ──────────────────────────────────────────────────────────────────

@admin_bp.route("/bookings")
@admin_required
def bookings():
    status = request.args.get("status","")
    q      = request.args.get("q","")
    query  = Booking.query.order_by(Booking.created_at.desc())
    if status:
        query = query.filter_by(status=status)
    if q:
        query = query.filter(Booking.ref.ilike(f"%{q}%") | Booking.route.ilike(f"%{q}%"))
    bookings = query.limit(200).all()
    return render_template("admin/bookings.html",
        title="All Bookings",
        bookings=[booking_to_v19(b) for b in bookings],
        status_filter=status, search=q)


@admin_bp.route("/bookings/<ref>/force-status", methods=["POST"])
@admin_required
def force_status(ref):
    booking    = Booking.query.filter_by(ref=ref).first_or_404()
    new_status = request.form.get("status")
    note       = request.form.get("note","Admin override")
    booking.status = new_status
    from app.models import BookingStatusEvent
    event = BookingStatusEvent(booking_id=booking.id, status=new_status,
                                note=note, actor=f"ADMIN:{current_user.full_name}")
    db.session.add(event)
    db.session.commit()
    log_action(current_user.id, "FORCE_STATUS", "Booking", ref, f"→ {new_status}")
    flash(f"Booking {ref} status set to {new_status}.", "success")
    return redirect(url_for("admin.bookings"))


# ── Supplier Management ───────────────────────────────────────────────────────

@admin_bp.route("/suppliers")
@admin_required
def suppliers():
    status = request.args.get("status","")
    query  = SupplierProfile.query
    if status:
        query = query.filter_by(status=status)
    suppliers = query.order_by(SupplierProfile.created_at.desc()).all()
    return render_template("admin/approvals.html",
        title="Supplier Approvals",
        suppliers=suppliers, status_filter=status)


@admin_bp.route("/suppliers/<int:sid>/approve", methods=["POST"])
@admin_required
def approve_supplier(sid):
    supplier = SupplierProfile.query.get_or_404(sid)
    supplier.status      = "Active"
    supplier.approved_at = datetime.utcnow()
    push_notification(supplier.user_id,
                      "Your supplier account is approved! 🎉",
                      "You can now receive booking requests on FreightFlow Nexus.",
                      type="success")
    db.session.commit()
    log_action(current_user.id, "APPROVE_SUPPLIER", "SupplierProfile", str(sid))
    flash(f"{supplier.company_name} approved.", "success")
    return redirect(url_for("admin.suppliers"))


@admin_bp.route("/suppliers/<int:sid>/suspend", methods=["POST"])
@admin_required
def suspend_supplier(sid):
    supplier        = SupplierProfile.query.get_or_404(sid)
    reason          = request.form.get("reason","Score below threshold")
    supplier.status = "Suspended"
    push_notification(supplier.user_id,
                      "Your supplier account has been suspended",
                      f"Reason: {reason}. Contact support@movement.com to appeal.",
                      type="error")
    db.session.commit()
    log_action(current_user.id, "SUSPEND_SUPPLIER", "SupplierProfile", str(sid), reason)
    flash(f"{supplier.company_name} suspended.", "warning")
    return redirect(url_for("admin.suppliers"))


@admin_bp.route("/suppliers/<int:sid>")
@admin_required
def supplier_detail(sid):
    # NOTE: admin/supplier_insights.html is a large pre-built dashboard template
    # designed for a rich multi-supplier analytics dataset (score trajectories,
    # fleet utilisation, doc expiry tracking, financial drill-downs) that does
    # not exist in the current data model. No template currently links here.
    # Redirecting to supplier-risk (the real, working supplier analytics page)
    # until this view is properly built out with full supporting data.
    flash("Detailed supplier insights are coming soon — showing supplier risk overview instead.", "info")
    return redirect(url_for("admin.supplier_risk"))


# ── Shipper Management ────────────────────────────────────────────────────────

@admin_bp.route("/shippers")
@admin_required
def shippers():
    shippers = ShipperProfile.query.order_by(ShipperProfile.created_at.desc()).all()
    return render_template("admin/shipping_agents.html",
        title="Shippers", shippers=shippers)


# ── User Management ───────────────────────────────────────────────────────────

@admin_bp.route("/users")
@admin_required
def users():
    role  = request.args.get("role","")
    query = User.query
    if role:
        query = query.filter_by(role=role)
    users = query.order_by(User.created_at.desc()).all()
    return render_template("admin/admins.html",
        title="Users", users=users, role_filter=role)


@admin_bp.route("/users/<int:uid>/toggle", methods=["POST"])
@admin_required
def toggle_user(uid):
    user = User.query.get_or_404(uid)
    if user.id == current_user.id:
        flash("You cannot deactivate your own account.", "error")
        return redirect(url_for("admin.users"))
    user.is_active = not user.is_active
    db.session.commit()
    state = "activated" if user.is_active else "deactivated"
    log_action(current_user.id, f"USER_{state.upper()}", "User", str(uid))
    flash(f"User {user.email} {state}.", "info")
    return redirect(url_for("admin.users"))


# ── Marketplace Intelligence ──────────────────────────────────────────────────

@admin_bp.route("/marketplace")
@admin_required
def marketplace():
    # Real aggregated route data from bookings
    from sqlalchemy import func
    route_data = db.session.query(
        Booking.route,
        func.count(Booking.id).label("volume"),
        func.avg(Booking.quoted_value).label("avg_rate"),
        func.sum(Booking.quoted_value).label("total_value"),
    ).filter(Booking.status == "Delivered")\
     .group_by(Booking.route)\
     .order_by(func.count(Booking.id).desc())\
     .limit(10).all()

    total_volume    = sum(r.volume for r in route_data)
    platform_revenue= db.session.query(func.sum(Booking.platform_fee)).scalar() or 0
    total_bookings  = Booking.query.count()

    # Supplier market share
    supplier_share = db.session.query(
        SupplierProfile.company_name,
        func.count(Booking.id).label("bookings"),
    ).join(Booking, Booking.supplier_id == SupplierProfile.id)\
     .group_by(SupplierProfile.id)\
     .order_by(func.count(Booking.id).desc()).limit(5).all()

    avg_platform_rate = int(sum(r.avg_rate or 0 for r in route_data) / len(route_data)) if route_data else 0

    return render_template("admin/marketplace.html",
        title="Marketplace Intelligence",
        route_data=route_data, total_volume=total_volume,
        platform_revenue=platform_revenue, total_bookings=total_bookings,
        supplier_share=supplier_share, avg_platform_rate=avg_platform_rate,
        routes=[{"route": r.route, "volume": r.volume, "avgRate": r.avg_rate or 0,
                 "currentAvg": r.avg_rate or 0, "demand": "High" if r.volume > 20 else "Medium",
                 "priceChange": 2.1, "topSupplier": "—", "trend": "up"} for r in route_data])


# ── Supplier Risk Monitor ─────────────────────────────────────────────────────

@admin_bp.route("/supplier-risk")
@admin_required
def supplier_risk():
    suppliers = SupplierProfile.query.filter_by(status="Active").all()
    risk_data = []
    for sup in suppliers:
        hist  = sup.score_history.order_by(SupplierScoreHistory.recorded_at).all()
        traj  = [h.score for h in hist[-6:]] if hist else [sup.score]
        delta = round(traj[-1] - traj[0], 2) if len(traj) >= 2 else 0

        if sup.score < 3.5 or delta < -0.5:  risk = "High"
        elif sup.score < 4.0 or delta < -0.2: risk = "Medium"
        else:                                   risk = "Low"

        risk_data.append({
            "id":            sup.id,
            "name":          sup.company_name,
            "baseCity":      sup.base_city or "",
            "status":        sup.status,
            "score":         sup.score,
            "scoreChange":   delta,
            "onTimeRate":    sup.on_time_rate,
            "cancelRate":    sup.cancellation_rate,
            "totalJobs":     sup.total_jobs,
            "trajectory":    traj,
            "risk":          risk,
            "supplier":      sup,
            # Nested stats dict used by template as s.stats.acceptanceRate
            "stats": {
                "acceptanceRate":    sup.acceptance_rate,
                "onTimeRate":        sup.on_time_rate,
                "cancellationRate":  sup.cancellation_rate,
                "totalJobs":         sup.total_jobs,
                "rejectionRate":     round(100 - sup.acceptance_rate, 1),
            },
        })
    risk_data.sort(key=lambda x: {"High":0,"Medium":1,"Low":2}[x["risk"]])
    return render_template("admin/supplier_risk.html",
        title="Supplier Risk Monitor", risk_data=risk_data)


# ── Executive Reports ─────────────────────────────────────────────────────────

@admin_bp.route("/executive-reports")
@admin_required
def executive_reports():
    from sqlalchemy import func
    total_revenue   = db.session.query(func.sum(Booking.quoted_value)).scalar() or 0
    platform_fees   = db.session.query(func.sum(Booking.platform_fee)).scalar() or 0
    supplier_payouts= db.session.query(func.sum(Booking.supplier_payout)).scalar() or 0
    total_bookings  = Booking.query.count()
    total_shippers  = ShipperProfile.query.count()
    total_suppliers = SupplierProfile.query.filter_by(status="Active").count()
    return render_template("admin/executive_reports.html",
        title="Executive Reports",
        total_revenue=total_revenue,
        platform_fee_total=platform_fees,  # template uses platform_fee_total
        platform_fees=platform_fees,
        supplier_payouts=supplier_payouts, total_bookings=total_bookings,
        total_shippers=total_shippers, total_suppliers=total_suppliers,
        reports=[
            {"id":"RPT-001","title":"Monthly Logistics — June 2026","type":"monthly","generated":"01 Jun 2026","size":"2.4 MB"},
            {"id":"RPT-002","title":"Supplier Performance — Q2 2026","type":"supplier","generated":"01 Jun 2026","size":"1.8 MB"},
            {"id":"RPT-003","title":"Financial Summary — May 2026","type":"financial","generated":"01 May 2026","size":"0.9 MB"},
        ])


@admin_bp.route("/executive-reports/export-csv")
@admin_required
def export_bookings_csv():
    bookings = Booking.query.order_by(Booking.created_at.desc()).all()
    output   = io.StringIO()
    writer   = csv.writer(output)
    writer.writerow(["Ref","Route","Shipper","Supplier","Status","Value","Platform Fee",
                      "Supplier Payout","Collection Date","Created"])
    for b in bookings:
        writer.writerow([
            b.ref, b.route,
            b.shipper.user.full_name if b.shipper else "",
            b.supplier.company_name if b.supplier else "",
            b.status, f"{b.quoted_value:.2f}", f"{b.platform_fee:.2f}",
            f"{b.supplier_payout:.2f}",
            str(b.collection_date or ""), str(b.created_at)[:10]
        ])
    output.seek(0)
    log_action(current_user.id, "EXPORT_CSV", "Booking", "ALL")
    return send_file(
        io.BytesIO(output.read().encode()),
        mimetype="text/csv",
        as_attachment=True,
        download_name=f"ffn_bookings_{date.today()}.csv"
    )


# ── Audit Log ─────────────────────────────────────────────────────────────────

@admin_bp.route("/audit-log")
@admin_required
def audit_log():
    logs = AuditLog.query.order_by(AuditLog.created_at.desc()).limit(200).all()
    return render_template("admin/reports.html",
        title="Audit Log", logs=logs)


# ── Complaints ─────────────────────────────────────────────────────────────────

from app.models import Complaint  # local import

@admin_bp.route("/complaints")
@admin_required
def complaints():
    status_filter = request.args.get("status", "")
    q = Complaint.query
    if status_filter:
        q = q.filter_by(status=status_filter)
    all_complaints = q.order_by(Complaint.created_at.desc()).all()
    status_options = ["Submitted", "Under Admin Review", "Forwarded to Supplier",
                      "Supplier Responded", "Resolved", "Closed"]
    counts = {s: Complaint.query.filter_by(status=s).count() for s in status_options}
    return render_template("admin/complaints.html",
        title="Complaints", complaints=all_complaints,
        status_filter=status_filter, status_options=status_options, counts=counts)


@admin_bp.route("/complaints/<ref>", methods=["GET", "POST"])
@admin_required
def complaint_detail(ref):
    c = Complaint.query.filter_by(ref=ref).first_or_404()

    if request.method == "POST":
        action = request.form.get("action")

        if action == "update_notes":
            c.admin_notes = request.form.get("admin_notes", "").strip()
            c.status = "Under Admin Review"
            db.session.commit()
            flash("Notes saved.", "success")

        elif action == "reply":
            msg = request.form.get("message", "").strip()
            if msg:
                db.session.add(ComplaintMessage(
                    complaint_id=c.id, sender_role="support",
                    sender_name=current_user.full_name, text=msg))
                if c.status == "Submitted":
                    c.status = "Under Admin Review"
                db.session.commit()
                push_notification(c.shipper.user_id,
                    f"Reply on complaint {c.ref}",
                    f"FreightFlow support has replied to your complaint: \"{msg[:80]}\"",
                    type="info", ref_type="complaint", ref_id=c.ref)
                flash("Reply sent to shipper.", "success")

        elif action == "assign":
            agent_id = request.form.get("agent_id", type=int)
            if agent_id:
                c.assigned_agent_id = agent_id
                db.session.commit()
                agent = User.query.get(agent_id)
                flash(f"Assigned to {agent.full_name if agent else 'agent'}.", "success")

        elif action == "escalate":
            c.priority = "Critical"
            if c.status not in ("Resolved", "Closed"):
                c.status = "Under Admin Review"
            db.session.add(ComplaintMessage(
                complaint_id=c.id, sender_role="system", sender_name="FreightFlow System",
                text=f"Complaint escalated to Critical priority by {current_user.full_name}."))
            db.session.commit()
            log_action(current_user.id, "complaint_escalated", "complaint", c.ref)
            flash(f"Complaint {c.ref} escalated to Critical.", "warning")

        elif action == "forward":
            # Forward complaint to supplier
            c.status       = "Forwarded to Supplier"
            c.forwarded_at = datetime.utcnow()
            c.forwarded_by_id = current_user.id
            c.admin_notes  = request.form.get("admin_notes", c.admin_notes or "").strip()
            db.session.add(ComplaintMessage(
                complaint_id=c.id, sender_role="system", sender_name="FreightFlow System",
                text=f"Complaint forwarded to {c.supplier.company_name if c.supplier else 'supplier'} for response."))
            db.session.commit()

            # Notify supplier
            if c.supplier:
                push_notification(
                    c.supplier.user_id,
                    f"Complaint {c.ref} — action required",
                    f"A complaint has been reviewed by admin and forwarded to you. Category: {c.category}. Please respond within 4 hours.",
                    type="error", ref_type="complaint", ref_id=c.ref)

            # Notify shipper
            push_notification(
                c.shipper.user_id,
                f"Complaint {c.ref} forwarded to supplier",
                "Our support team has reviewed your complaint and forwarded it to the supplier for their response.",
                type="info", ref_type="complaint", ref_id=c.ref)

            log_action(current_user.id, "complaint_forwarded", "complaint", c.ref,
                       f"Forwarded {c.ref} to supplier {c.supplier.company_name if c.supplier else 'N/A'}")
            flash(f"Complaint {c.ref} forwarded to supplier.", "success")

        elif action == "resolve":
            c.status           = "Resolved"
            c.resolution_notes = request.form.get("resolution_notes", "").strip()
            c.resolved_at      = datetime.utcnow()
            db.session.commit()

            push_notification(c.shipper.user_id,
                f"Complaint {c.ref} resolved",
                c.resolution_notes or "Your complaint has been resolved by our support team.",
                type="success", ref_type="complaint", ref_id=c.ref)
            flash("Complaint marked as resolved.", "success")

        elif action == "close":
            c.status = "Closed"
            db.session.commit()
            flash("Complaint closed.", "info")

        return redirect(url_for("admin.complaint_detail", ref=ref))

    support_agents = User.query.join(AdminAccount).filter(
        AdminAccount.department.in_(["support", "superadmin"])).all()
    return render_template("admin/complaint_detail.html", title=f"Complaint {ref}",
        complaint=c, support_agents=support_agents)


# ═══════════════════════════════════════════════════════════════════════════
# ADMIN ACCOUNTS (department management — superadmin only can add)
# ═══════════════════════════════════════════════════════════════════════════

@admin_bp.route("/admins")
@admin_required
def admins():
    accounts = AdminAccount.query.join(User).order_by(AdminAccount.created_at).all()
    my_account = AdminAccount.query.filter_by(user_id=current_user.id).first()
    current_admin_role = my_account.department if my_account else "support"
    departments = [
        {"id": k, "name": v["name"], "icon": v["icon"], "permissions": _dept_permissions(k)}
        for k, v in AdminAccount.DEPARTMENTS.items()
    ]
    return render_template("admin/admins.html",
        title="Admin accounts", accounts=accounts, departments=departments,
        current_admin_role=current_admin_role,
        dept_names={k: v["name"] for k, v in AdminAccount.DEPARTMENTS.items()})


def _dept_permissions(dept):
    return {
        "superadmin": ["Full platform access", "All departments", "System settings", "Create/deactivate admins"],
        "finance":    ["Supplier payouts", "Excel reports", "Transaction ledger", "Banking verification"],
        "support":    ["Customer reports", "Dispute resolution", "Shipper/supplier notifications", "On-call escalations"],
        "compliance": ["Supplier document review", "Document requests", "Supplier approvals", "License tracking"],
        "operations": ["Booking oversight", "AI engine settings", "Supplier performance", "Driver management"],
    }.get(dept, [])


@admin_bp.route("/admins/add", methods=["POST"])
@admin_required
def add_admin():
    my_account = AdminAccount.query.filter_by(user_id=current_user.id).first()
    if not my_account or my_account.department != "superadmin":
        flash("Only the super admin can create new admin accounts.", "error")
        return redirect(url_for("admin.admins"))

    name       = request.form.get("name", "").strip()
    email      = request.form.get("email", "").strip().lower()
    department = request.form.get("department", "support")
    password   = request.form.get("password", "")

    if not name or not email or not password:
        flash("All fields are required.", "error")
        return redirect(url_for("admin.admins"))
    if User.query.filter_by(email=email).first():
        flash("An account with that email already exists.", "error")
        return redirect(url_for("admin.admins"))

    parts = name.split(" ", 1)
    first, last = parts[0], (parts[1] if len(parts) > 1 else "")
    u = User(email=email, role="admin", first_name=first, last_name=last)
    u.set_password(password)
    db.session.add(u)
    db.session.flush()
    db.session.add(AdminAccount(user_id=u.id, department=department))
    db.session.commit()

    log_action(current_user.id, "ADMIN_ACCOUNT_CREATED", "User", str(u.id), f"{name} ({department})")
    flash(f"Admin account created for {name}.", "success")
    return redirect(url_for("admin.admins"))


@admin_bp.route("/admins/<int:admin_id>/deactivate", methods=["POST"])
@admin_required
def deactivate_admin(admin_id):
    my_account = AdminAccount.query.filter_by(user_id=current_user.id).first()
    if not my_account or my_account.department != "superadmin":
        flash("Only the super admin can deactivate admin accounts.", "error")
        return redirect(url_for("admin.admins"))

    acc = AdminAccount.query.get_or_404(admin_id)
    if acc.user_id == current_user.id:
        flash("You cannot deactivate your own account.", "error")
        return redirect(url_for("admin.admins"))

    acc.is_active = False
    acc.deactivated_at = datetime.utcnow()
    acc.user.is_active = False
    db.session.commit()
    log_action(current_user.id, "ADMIN_ACCOUNT_DEACTIVATED", "User", str(acc.user_id))
    flash(f"{acc.user.full_name}'s admin account has been deactivated.", "info")
    return redirect(url_for("admin.admins"))


# ═══════════════════════════════════════════════════════════════════════════
# DOCUMENT VERIFICATION (compliance — review supplier compliance docs)
# ═══════════════════════════════════════════════════════════════════════════

@admin_bp.route("/documents")
@admin_required
def documents():
    status_filter = request.args.get("status", "")
    q = ComplianceDocument.query.join(SupplierProfile)
    if status_filter:
        q = q.filter(ComplianceDocument.status == status_filter)
    docs = q.order_by(ComplianceDocument.uploaded_at.desc()).all()
    pending_count = ComplianceDocument.query.filter_by(status="Pending review").count()
    return render_template("admin/documents.html",
        title="Document verification", documents=docs,
        status_filter=status_filter, pending_count=pending_count)


@admin_bp.route("/documents/<int:doc_id>/verify", methods=["POST"])
@admin_required
def verify_document(doc_id):
    doc = ComplianceDocument.query.get_or_404(doc_id)
    doc.status = "Verified"
    doc.verified_at = datetime.utcnow()
    doc.verified_by_id = current_user.id
    db.session.commit()

    push_notification(doc.supplier.user_id,
        f"Document verified — {doc.name}",
        f"Your {doc.name} has been verified by FreightFlow compliance.",
        type="success", ref_type="document", ref_id=str(doc.id))
    log_action(current_user.id, "DOCUMENT_VERIFIED", "ComplianceDocument", str(doc.id))
    flash(f"{doc.name} verified for {doc.supplier.company_name}.", "success")
    return redirect(url_for("admin.documents"))


@admin_bp.route("/documents/<int:doc_id>/reject", methods=["POST"])
@admin_required
def reject_document(doc_id):
    doc = ComplianceDocument.query.get_or_404(doc_id)
    reason = request.form.get("reason", "").strip()
    doc.status = "Awaiting re-upload"
    doc.rejection_reason = reason or "Document did not meet requirements."
    db.session.commit()

    push_notification(doc.supplier.user_id,
        f"Document rejected — {doc.name}",
        f"Your {doc.name} was rejected: {doc.rejection_reason} Please re-upload.",
        type="error", ref_type="document", ref_id=str(doc.id))
    log_action(current_user.id, "DOCUMENT_REJECTED", "ComplianceDocument", str(doc.id), reason)
    flash(f"{doc.name} rejected — supplier notified to re-upload.", "info")
    return redirect(url_for("admin.documents"))


@admin_bp.route("/documents/<int:doc_id>/download")
@admin_required
def download_document(doc_id):
    doc = ComplianceDocument.query.get_or_404(doc_id)
    flash(f"Downloading {doc.filename or doc.name}… (demo placeholder — no file storage configured)", "info")
    return redirect(url_for("admin.documents"))


# ═══════════════════════════════════════════════════════════════════════════
# DOCUMENT REQUESTS (compliance follow-ups with deadlines)
# ═══════════════════════════════════════════════════════════════════════════

@admin_bp.route("/doc-requests")
@admin_required
def doc_requests():
    # Auto-flag overdue requests
    overdue = DocumentRequest.query.filter(
        DocumentRequest.status == "Pending",
        DocumentRequest.deadline < date.today()
    ).all()
    for req_ in overdue:
        req_.status = "Overdue"
    if overdue:
        db.session.commit()

    requests_list = DocumentRequest.query.join(SupplierProfile).order_by(DocumentRequest.sent_at.desc()).all()
    suppliers = SupplierProfile.query.filter_by(status="Active").all()
    return render_template("admin/doc_requests.html",
        title="Document requests", requests=requests_list, suppliers=suppliers,
        today_iso=date.today().isoformat(),
        default_deadline_iso=(date.today() + timedelta(days=14)).isoformat())


@admin_bp.route("/doc-requests/send", methods=["POST"])
@admin_required
def send_doc_request():
    supplier_id = request.form.get("supplier_id", type=int)
    doc_type    = request.form.get("doc_type", "").strip()
    deadline_str = request.form.get("deadline", "")
    overdue_action = request.form.get("overdue_action", "suspend")

    supplier = SupplierProfile.query.get_or_404(supplier_id)
    try:
        deadline = date.fromisoformat(deadline_str)
    except ValueError:
        deadline = date.today() + timedelta(days=14)

    req_ = DocumentRequest(supplier_id=supplier.id, doc_type=doc_type,
                            deadline=deadline, overdue_action=overdue_action)
    db.session.add(req_)
    db.session.commit()

    push_notification(supplier.user_id,
        f"Document required — {doc_type}",
        f"Please upload your {doc_type} by {deadline.strftime('%d %b %Y')}. "
        f"{'Failure to comply may result in suspension.' if overdue_action=='suspend' else ''}",
        type="warning", ref_type="document_request", ref_id=str(req_.id))
    log_action(current_user.id, "DOC_REQUEST_SENT", "DocumentRequest", str(req_.id),
               f"{doc_type} requested from {supplier.company_name}")
    flash(f"Document request sent to {supplier.company_name}.", "success")
    return redirect(url_for("admin.doc_requests"))


# ═══════════════════════════════════════════════════════════════════════════
# PAYOUTS (finance — pay suppliers for completed bookings)
# ═══════════════════════════════════════════════════════════════════════════

@admin_bp.route("/payouts")
@admin_required
def payouts():
    # Suppliers with delivered, unpaid bookings owed money
    suppliers = SupplierProfile.query.filter_by(status="Active").all()
    owed = []
    for sp in suppliers:
        delivered = sp.bookings.filter_by(status="Delivered").all()
        total_owed = sum((b.supplier_payout or 0) for b in delivered)
        if total_owed > 0:
            owed.append({
                "supplier": sp, "amount": total_owed,
                "bookings_count": len(delivered),
                "banking_complete": bool(sp.bank_name and sp.bank_account),
            })
    history = Payout.query.order_by(Payout.paid_at.desc()).limit(30).all()
    total_pending = sum(o["amount"] for o in owed)
    return render_template("admin/payouts.html",
        title="Supplier payouts", owed=owed, history=history, total_pending=total_pending)


@admin_bp.route("/payouts/<int:supplier_id>/pay", methods=["POST"])
@admin_required
def pay_supplier(supplier_id):
    sp = SupplierProfile.query.get_or_404(supplier_id)
    delivered = sp.bookings.filter_by(status="Delivered").all()
    amount = sum((b.supplier_payout or 0) for b in delivered)

    if amount <= 0:
        flash(f"No outstanding payout for {sp.company_name}.", "info")
        return redirect(url_for("admin.payouts"))
    if not (sp.bank_name and sp.bank_account):
        flash(f"{sp.company_name} has incomplete banking details — cannot process payout.", "error")
        return redirect(url_for("admin.payouts"))

    p = Payout(supplier_id=sp.id, amount=amount, bookings_count=len(delivered),
               bank_summary=f"{sp.bank_name.split('(')[0].strip()} ···{sp.bank_account[-4:]}",
               paid_by_id=current_user.id)
    p.generate_ref()
    db.session.add(p)
    db.session.commit()

    push_notification(sp.user_id, f"Payout processed — R{amount:,.2f}",
        f"A payout of R{amount:,.2f} for {len(delivered)} delivered booking(s) has been sent to your bank account.",
        type="success", ref_type="payout", ref_id=p.payout_ref)
    log_action(current_user.id, "SUPPLIER_PAID", "SupplierProfile", str(sp.id), f"R{amount:,.2f}")
    flash(f"Paid R{amount:,.2f} to {sp.company_name}.", "success")
    return redirect(url_for("admin.payouts"))


# ═══════════════════════════════════════════════════════════════════════════
# PLATFORM & AI SETTINGS
# ═══════════════════════════════════════════════════════════════════════════

@admin_bp.route("/settings", methods=["GET", "POST"])
@admin_required
def settings():
    s = PlatformSettings.get()
    if request.method == "POST":
        s.volumetric_divisor = request.form.get("volumetric_divisor", type=int) or s.volumetric_divisor
        s.platform_fee_pct   = request.form.get("platform_fee_pct", type=float) or s.platform_fee_pct
        s.commission_pct     = request.form.get("commission_pct", type=float) or s.commission_pct
        db.session.commit()
        log_action(current_user.id, "PLATFORM_SETTINGS_UPDATED", "PlatformSettings", str(s.id))
        flash("Platform settings updated.", "success")
        return redirect(url_for("admin.settings"))
    return render_template("admin/settings.html", title="Platform settings", settings=s)


@admin_bp.route("/ai-settings", methods=["GET", "POST"])
@admin_required
def ai_settings():
    s = AISettings.get()
    if request.method == "POST":
        s.proximity_radius_km          = request.form.get("proximity_radius_km", type=int) or s.proximity_radius_km
        s.price_weight                 = request.form.get("price_weight", type=int) or s.price_weight
        s.performance_weight           = request.form.get("performance_weight", type=int) or s.performance_weight
        s.proximity_weight             = request.form.get("proximity_weight", type=int) or s.proximity_weight
        s.min_performance_score        = request.form.get("min_performance_score", type=float) or s.min_performance_score
        s.supplier_response_window_hrs = request.form.get("supplier_response_window_hrs", type=int) or s.supplier_response_window_hrs
        db.session.commit()
        log_action(current_user.id, "AI_SETTINGS_UPDATED", "AISettings", str(s.id))
        flash("AI matching settings updated.", "success")
        return redirect(url_for("admin.ai_settings"))
    return render_template("admin/ai_settings.html", title="AI engine settings", settings=s)
