from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import anthropic, os, json, re
from twilio.rest import Client
from twilio.twiml.messaging_response import MessagingResponse
from sendgrid import SendGridAPIClient
from sendgrid.mail import Mail
import googlemaps
from typing import Optional

app = FastAPI()

app.add_middleware(CORSMiddleware,
    allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

# ── Env vars (set in Railway) ─────────────────────────────────
AI    = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
TWILIO= Client(os.environ["TWILIO_ACCOUNT_SID"], os.environ["TWILIO_AUTH_TOKEN"])
TWILIO_NUM = os.environ.get("TWILIO_PHONE_NUMBER", "+18882432268")
GMAPS = googlemaps.Client(key=os.environ["GOOGLE_PLACES_API_KEY"])
SG    = SendGridAPIClient(os.environ["SENDGRID_API_KEY"])
FROM_EMAIL = os.environ.get("BIDBOT_FROM_EMAIL", "hello@getbidbot.com")
APP_URL = os.environ.get("APP_BASE_URL", "https://getbidbot.com")

# ── In-memory job store (swap for Redis/DB in production) ─────
jobs = {}
sms_sessions = {}

class BidRequest(BaseModel):
    service_category: str
    service_description: str
    zip_code: str
    budget_range: str = "Not sure yet"
    timeline: str = "flexible"
    priority: str = "price"
    special_requirements: str = ""
    num_vendors: int = 3
    email: str = ""
    phone: str = ""
    user_id: str = ""

@app.get("/")
def root():
    return {"status": "BidBot backend running"}

@app.get("/health")
def health():
    return {"ok": True}

@app.post("/bid/start")
async def start_bid(req: BidRequest):
    import uuid, time
    job_id = str(uuid.uuid4())[:8]
    jobs[job_id] = {
        "id": job_id, "status": "searching",
        "service": req.service_category,
        "description": req.service_description,
        "zip": req.zip_code, "budget": req.budget_range,
        "timeline": req.timeline, "priority": req.priority,
        "special": req.special_requirements,
        "email": req.email, "phone": req.phone,
        "user_id": req.user_id,
        "suppliers": [], "quotes": [], "created": time.time()
    }
    # Kick off async pipeline (simplified — runs synchronously for MVP)
    import asyncio
    asyncio.create_task(run_pipeline(job_id))
    return {"job_id": job_id, "status": "searching",
            "dashboard_url": f"{APP_URL}/dashboard?job={job_id}"}

@app.get("/bid/status/{job_id}")
def bid_status(job_id: str):
    job = jobs.get(job_id)
    if not job:
        return {"error": "Job not found"}, 404
    return job

async def run_pipeline(job_id: str):
    """Core 10-step BidBot pipeline"""
    job = jobs[job_id]
    try:
        # Step 1-2: Find suppliers via Google Places
        job["status"] = "finding_suppliers"
        places = GMAPS.places(
            query=f"{job['service']} near {job['zip']}",
            type="establishment"
        )
        suppliers = []
        for p in places.get("results", [])[:5]:
            detail = GMAPS.place(p["place_id"], fields=["name","formatted_phone_number","website","rating","formatted_address"])
            d = detail.get("result", {})
            suppliers.append({
                "name": d.get("name", p.get("name")),
                "phone": d.get("formatted_phone_number", ""),
                "website": d.get("website", ""),
                "rating": d.get("rating", 0),
                "address": d.get("formatted_address", "")
            })
        job["suppliers"] = suppliers
        job["status"] = "contacting_suppliers"

        # Step 3-4: Generate RFQ emails via Claude + send via SendGrid
        rfq_prompt = f"""Write a professional Request-for-Quote email for:
Service: {job['service']}
Description: {job['description']}
ZIP: {job['zip']}
Budget: {job['budget']}
Timeline: {job['timeline']}
Special requirements: {job['special']}

Keep it concise, professional, and request an itemized quote within 24 hours.
End with: Reply to this email or visit {APP_URL}/quote/{job_id} to submit your quote."""

        rfq_msg = AI.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=500,
            messages=[{"role":"user","content":rfq_prompt}]
        )
        rfq_body = rfq_msg.content[0].text

        # Send emails to suppliers
        for supplier in suppliers:
            if supplier.get("website"):
                try:
                    msg = Mail(
                        from_email=FROM_EMAIL,
                        to_emails=FROM_EMAIL,  # In prod: extract supplier email
                        subject=f"Quote Request: {job['service']} — {job['zip']}",
                        plain_text_content=rfq_body
                    )
                    SG.send(msg)
                except Exception as e:
                    print(f"Email send error: {e}")

        # Step 5-8: Simulate quote collection + AI scoring (MVP: Claude generates sample quotes)
        job["status"] = "collecting_quotes"
        scoring_prompt = f"""You are BidBot AI. Generate realistic market data for:
Service: {job['service']} in ZIP {job['zip']}
Budget range: {job['budget']}
User priority: {job['priority']}

Return JSON only with this structure:
{{
  "market_low": 0,
  "market_avg": 0,
  "market_high": 0,
  "quotes": [
    {{"vendor": "Name", "price": 0, "timeline": "X weeks", "warranty": "X years",
     "score": 0, "notes": "brief note", "is_top_pick": false}}
  ],
  "top_pick_index": 0,
  "savings_vs_avg": 0
}}
Generate 3 realistic quotes. Mark the best value as top_pick."""

        score_msg = AI.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=800,
            messages=[{"role":"user","content":scoring_prompt}]
        )
        raw = score_msg.content[0].text
        # Strip markdown fences if present
        raw = re.sub(r"```json|```","",raw).strip()
        quote_data = json.loads(raw)
        job["quotes"] = quote_data
        job["status"] = "generating_script"

        # Step 9: Generate negotiation script
        top = quote_data["quotes"][quote_data["top_pick_index"]]
        neg_prompt = f"""Write a concise word-for-word negotiation script for:
Vendor: {top['vendor']}
Their quote: ${top['price']}
Target price (10% off): ${int(top['price']*0.9)}
Service: {job['service']}
User priority: {job['priority']}

Include: opening line, the ask, silence tip, 2 pushback responses, seal-the-deal line, walk-away line.
Be specific to this vendor and price."""

        neg_msg = AI.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=600,
            messages=[{"role":"user","content":neg_prompt}]
        )
        job["negotiation_script"] = neg_msg.content[0].text
        job["status"] = "complete"

        # Step 10: Notify user
        if job.get("email"):
            notify = Mail(
                from_email=FROM_EMAIL,
                to_emails=job["email"],
                subject=f"✅ Your BidBot results are ready — {job['service']}",
                plain_text_content=f"""Your BidBot results are ready!

Best quote: {top['vendor']} at ${top['price']}
Top pick score: {top['score']}/100

View your full comparison and negotiation script:
{APP_URL}/dashboard?job={job['id']}

— BidBot"""
            )
            try:
                SG.send(notify)
            except Exception as e:
                print(f"Notify email error: {e}")

        if job.get("phone"):
            try:
                TWILIO.messages.create(
                    body=f"✅ BidBot: Your {job['service']} quotes are ready. Best: {top['vendor']} at ${top['price']}. View: {APP_URL}/dashboard?job={job['id']}",
                    from_=TWILIO_NUM,
                    to=job["phone"]
                )
            except Exception as e:
                print(f"SMS notify error: {e}")

    except Exception as e:
        job["status"] = "error"
        job["error"] = str(e)
        print(f"Pipeline error for {job_id}: {e}")

# ── SMS/WhatsApp inbound webhook ──────────────────────────────
@app.post("/sms/inbound")
async def sms_inbound(request: Request):
    form = await request.form()
    from_num = form.get("From", "")
    body = form.get("Body", "").strip()
    resp = MessagingResponse()

    session = sms_sessions.get(from_num, {"step": 0})

    STEPS = [
        ("What service do you need? (e.g. Roofing, HVAC, Plumbing, Electrical, Landscaping, or type yours)", "service"),
        ("What's your ZIP code?", "zip"),
        ("What's your budget range? (e.g. Under $1k / $1k-$5k / $5k-$15k / $15k-$30k / Over $30k)", "budget"),
        ("What matters most? Reply: 1=Lowest price  2=Best quality  3=Fastest  4=Best warranty", "priority"),
        ("Briefly describe your project (or reply SKIP):", "description"),
    ]
    PRIORITY_MAP = {"1":"price","2":"quality","3":"speed","4":"warranty"}

    if body.upper() in ["BID","START","HI","HELLO","HEY","GO"]:
        sms_sessions[from_num] = {"step":0}
        resp.message(f"👋 Welcome to BidBot! I'll find local suppliers, collect 3+ quotes, and write your negotiation script.

{STEPS[0][0]}")
        return str(resp)

    step = session.get("step", 0)

    if step < len(STEPS):
        field = STEPS[step][1]
        val = body if body.upper() != "SKIP" else ""
        if field == "priority":
            val = PRIORITY_MAP.get(body, "price")
        session[field] = val
        session["step"] = step + 1
        sms_sessions[from_num] = session

        if step + 1 < len(STEPS):
            resp.message(STEPS[step+1][0])
        else:
            # All collected — submit bid
            import uuid
            job_id = str(uuid.uuid4())[:8]
            import asyncio
            jobs[job_id] = {
                "id": job_id, "status": "searching",
                "service": session.get("service","General services"),
                "description": session.get("description",""),
                "zip": session.get("zip",""),
                "budget": session.get("budget","Not sure"),
                "timeline": "flexible",
                "priority": session.get("priority","price"),
                "special": "", "email": "", "phone": from_num,
                "suppliers": [], "quotes": [], "created": 0
            }
            asyncio.create_task(run_pipeline(job_id))
            sms_sessions[from_num] = {"step":0}
            resp.message(f"✅ Got it! BidBot is now finding suppliers and collecting quotes for your {session.get('service','request')} in {session.get('zip','')}. I'll text you when results are ready (usually under 2 hours).

Track progress: {APP_URL}/dashboard?job={job_id}&from=sms")
    else:
        resp.message("Text BID to start a new bid request.")

    return str(resp)

@app.get("/quote/{job_id}")
def quote_form(job_id: str):
    return {"message": f"Supplier quote form for job {job_id}", "job_id": job_id}

@app.post("/quote/{job_id}")
async def submit_quote(job_id: str, request: Request):
    data = await request.json()
    job = jobs.get(job_id, {})
    if "quotes" not in job:
        job["quotes"] = []
    job["quotes"].append(data)
    return {"received": True}
