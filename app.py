import os
import json
from datetime import datetime, timedelta
import pytz
from dateutil import parser as dt_parser
from flask import Flask, request, jsonify
from google.oauth2 import service_account
from googleapiclient.discovery import build

app = Flask(__name__)

TIMEZONE = "America/Denver"
CALENDAR_ID = os.environ.get("GOOGLE_CALENDAR_ID", "primary")

# Mon-Fri 9am-9pm, Sat 11am-5pm, Sun closed
BUSINESS_HOURS = {
    0: (9, 21),
    1: (9, 21),
    2: (9, 21),
    3: (9, 21),
    4: (9, 21),
    5: (11, 17),
    6: None,
}

DAY_NAMES = {0: "Monday", 1: "Tuesday", 2: "Wednesday", 3: "Thursday",
             4: "Friday", 5: "Saturday", 6: "Sunday"}


def get_calendar_service():
    creds_json = os.environ.get("GOOGLE_CREDENTIALS_JSON")
    creds_dict = json.loads(creds_json)
    creds = service_account.Credentials.from_service_account_info(
        creds_dict,
        scopes=["https://www.googleapis.com/auth/calendar"]
    )
    return build("calendar", "v3", credentials=creds)


def get_available_slots(date_str, duration_minutes=60):
    tz = pytz.timezone(TIMEZONE)
    date = dt_parser.parse(date_str)
    if date.tzinfo is None:
        date = tz.localize(date)

    weekday = date.weekday()
    hours = BUSINESS_HOURS.get(weekday)
    if hours is None:
        return [], "closed"

    open_hour, close_hour = hours
    day_start = tz.localize(datetime(date.year, date.month, date.day, open_hour, 0))
    day_end = tz.localize(datetime(date.year, date.month, date.day, close_hour, 0))

    service = get_calendar_service()
    events_result = service.events().list(
        calendarId=CALENDAR_ID,
        timeMin=day_start.isoformat(),
        timeMax=day_end.isoformat(),
        singleEvents=True,
        orderBy="startTime"
    ).execute()

    busy = []
    for event in events_result.get("items", []):
        s = event["start"].get("dateTime", event["start"].get("date"))
        e = event["end"].get("dateTime", event["end"].get("date"))
        busy.append((
            datetime.fromisoformat(s).astimezone(tz),
            datetime.fromisoformat(e).astimezone(tz)
        ))

    slots = []
    current = day_start
    duration = timedelta(minutes=duration_minutes)
    while current + duration <= day_end:
        slot_end = current + duration
        if all(slot_end <= bs or current >= be for bs, be in busy):
            slots.append(current.strftime("%-I:%M %p"))
        current += timedelta(minutes=30)

    return slots, "open"


def find_appointment_by_phone(phone):
    """Search upcoming events for one matching the customer phone number."""
    tz = pytz.timezone(TIMEZONE)
    now = datetime.now(tz)
    service = get_calendar_service()
    events_result = service.events().list(
        calendarId=CALENDAR_ID,
        timeMin=now.isoformat(),
        maxResults=50,
        singleEvents=True,
        orderBy="startTime"
    ).execute()

    for event in events_result.get("items", []):
        desc = event.get("description", "")
        if phone in desc:
            return event

    return None


@app.route("/check_availability", methods=["POST"])
def check_availability():
    data = request.json or {}
    params = data.get("params", {})

    date_str = params.get("date")
    duration = int(params.get("duration_minutes", 60))

    if not date_str:
        return jsonify({"error": "date is required"})

    try:
        slots, status = get_available_slots(date_str, duration)
        if status == "closed":
            return jsonify({
                "available": False,
                "slots": [],
                "message": "We are closed on that day. We are open Monday through Friday 9 AM to 9 PM and Saturday 11 AM to 5 PM."
            })
        if not slots:
            return jsonify({
                "available": False,
                "slots": [],
                "message": "No availability on that date. Please try another day."
            })
        return jsonify({
            "available": True,
            "slots": slots,
            "message": f"Available times: {', '.join(slots)}"
        })
    except Exception as e:
        return jsonify({"error": str(e)})


@app.route("/book_appointment", methods=["POST"])
def book_appointment():
    data = request.json or {}
    params = data.get("params", {})

    service_name = params.get("service", "Massage")
    date_time_str = params.get("date_time")
    duration = int(params.get("duration_minutes", 60))
    customer_name = params.get("customer_name", "Guest")
    customer_phone = params.get("customer_phone", "")
    notes = params.get("notes", "")

    if not date_time_str:
        return jsonify({"error": "date_time is required"})

    try:
        tz = pytz.timezone(TIMEZONE)
        now = datetime.now(tz)
        default_dt = tz.localize(datetime(now.year, now.month, now.day))
        start_dt = dt_parser.parse(date_time_str, default=default_dt)
        if start_dt.tzinfo is None:
            start_dt = tz.localize(start_dt)
        if start_dt.year < now.year:
            start_dt = start_dt.replace(year=now.year)
        if start_dt < now:
            start_dt = start_dt.replace(year=now.year + 1)
        end_dt = start_dt + timedelta(minutes=duration)

        description = f"Service: {service_name}\nCustomer: {customer_name}\nPhone: {customer_phone}"
        if notes:
            description += f"\nNotes: {notes}"

        event = {
            "summary": f"{service_name} - {customer_name}",
            "description": description,
            "start": {"dateTime": start_dt.isoformat(), "timeZone": TIMEZONE},
            "end": {"dateTime": end_dt.isoformat(), "timeZone": TIMEZONE},
        }

        cal = get_calendar_service()
        created = cal.events().insert(calendarId=CALENDAR_ID, body=event).execute()
        pretty_time = start_dt.strftime("%A, %B %-d at %-I:%M %p")

        return jsonify({
            "success": True,
            "event_id": created["id"],
            "message": f"Appointment booked! {customer_name} is scheduled for {service_name} on {pretty_time}.",
            "appointment_time": pretty_time
        })
    except Exception as e:
        return jsonify({"error": str(e)})


@app.route("/cancel_appointment", methods=["POST"])
def cancel_appointment():
    data = request.json or {}
    params = data.get("params", {})

    event_id = params.get("event_id")
    customer_phone = params.get("customer_phone", "")

    try:
        cal = get_calendar_service()

        if not event_id and customer_phone:
            event = find_appointment_by_phone(customer_phone)
            if not event:
                return jsonify({
                    "success": False,
                    "message": "No upcoming appointment found for that phone number."
                })
            event_id = event["id"]

        if not event_id:
            return jsonify({"error": "event_id or customer_phone is required"})

        cal.events().delete(calendarId=CALENDAR_ID, eventId=event_id).execute()
        return jsonify({
            "success": True,
            "message": "Appointment cancelled successfully."
        })
    except Exception as e:
        return jsonify({"error": str(e)})


@app.route("/reschedule_appointment", methods=["POST"])
def reschedule_appointment():
    data = request.json or {}
    params = data.get("params", {})

    event_id = params.get("event_id")
    customer_phone = params.get("customer_phone", "")
    new_date_time_str = params.get("new_date_time")
    duration = int(params.get("duration_minutes", 60))

    if not new_date_time_str:
        return jsonify({"error": "new_date_time is required"})

    try:
        tz = pytz.timezone(TIMEZONE)
        cal = get_calendar_service()

        if not event_id and customer_phone:
            event = find_appointment_by_phone(customer_phone)
            if not event:
                return jsonify({
                    "success": False,
                    "message": "No upcoming appointment found for that phone number."
                })
            event_id = event["id"]

        if not event_id:
            return jsonify({"error": "event_id or customer_phone is required"})

        event = cal.events().get(calendarId=CALENDAR_ID, eventId=event_id).execute()

        now = datetime.now(tz)
        default_dt = tz.localize(datetime(now.year, now.month, now.day))
        new_start = dt_parser.parse(new_date_time_str, default=default_dt)
        if new_start.tzinfo is None:
            new_start = tz.localize(new_start)
        if new_start.year < now.year:
            new_start = new_start.replace(year=now.year)
        if new_start < now:
            new_start = new_start.replace(year=now.year + 1)
        new_end = new_start + timedelta(minutes=duration)

        event["start"] = {"dateTime": new_start.isoformat(), "timeZone": TIMEZONE}
        event["end"] = {"dateTime": new_end.isoformat(), "timeZone": TIMEZONE}

        updated = cal.events().update(calendarId=CALENDAR_ID, eventId=event_id, body=event).execute()
        pretty_time = new_start.strftime("%A, %B %-d at %-I:%M %p")

        return jsonify({
            "success": True,
            "event_id": updated["id"],
            "message": f"Appointment rescheduled to {pretty_time}.",
            "new_appointment_time": pretty_time
        })
    except Exception as e:
        return jsonify({"error": str(e)})


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok"})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
