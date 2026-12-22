import io
import os
import hmac
import hashlib
import json
import tempfile
import asyncio
import urllib.request
import urllib.error
import base64
import uuid
import time as _time
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor

import razorpay
import requests as http_requests
import fitz  # PyMuPDF
from PIL import Image
import ctypes
import ctypes.util

from flask import Flask, request, jsonify, send_from_directory, Response, render_template_string
from flask_cors import CORS

# ── ADD: new imports for subscription scan ──────────────────
import pdfplumber
import re
from collections import defaultdict
from pdfminer.pdfdocument import PDFPasswordIncorrect, PDFEncryptionError
try:
    from pdfplumber.utils.exceptions import PdfminerException
except ImportError:
    # Fallback for environments where the installed pdfplumber build is
    # missing this submodule (e.g. stale build cache, or a local file/folder
    # named "pdfplumber" shadowing the real package on the import path).
    # This should not happen with pdfplumber==0.11.4 as pinned in
    # requirements.txt — if you're seeing this fallback in production logs,
    # check for: (1) a file/folder literally named "pdfplumber" in the repo
    # root, (2) a stale Railway build cache (redeploy without cache).
    print("WARNING: pdfplumber.utils.exceptions.PdfminerException not found — "
          "using a fallback exception class. PDF password-protection "
          "detection for bank statements will be less precise until this "
          "is fixed. See comment above this line for likely causes.")
    class PdfminerException(Exception):
        pass

from asn1crypto import pem, x509 as asn1_x509
from pyhanko.pdf_utils.reader import PdfFileReader
from pyhanko.sign.validation import validate_pdf_signature, EmbeddedPdfSignature
from pyhanko_certvalidator import ValidationContext

# Help pyzbar find zbar on Railway/nix
try:
    ctypes.CDLL('libzbar.so.0')
except:
    try:
        ctypes.CDLL('/root/.nix-profile/lib/libzbar.so.0')
    except:
        pass
from pyzbar.pyzbar import decode

# ── APP INIT ──────────────────────────────────────────────
app = Flask(__name__)
CORS(app)

# Razorpay client
rzp = razorpay.Client(
    auth=(os.environ.get("RAZORPAY_KEY_ID"), os.environ.get("RAZORPAY_KEY_SECRET"))
)

# ── CCA CERTS FOLDER ─────────────────────────────────────
CERTS_FOLDER = os.path.join(os.path.dirname(__file__), "certs")


# ── SIGNATURE VALIDATOR HELPERS ───────────────────────────

def load_trust_roots():
    """Load all CCA/CA root certificates from the /certs folder."""
    certs = []
    if not os.path.exists(CERTS_FOLDER):
        return certs
    for fname in os.listdir(CERTS_FOLDER):
        if not fname.lower().endswith(('.cer', '.pem', '.crt')):
            continue
        fpath = os.path.join(CERTS_FOLDER, fname)
        try:
            with open(fpath, 'rb') as f:
                data = f.read()
            if pem.detect(data):
                _, _, der = pem.unarmor(data)
                certs.append(asn1_x509.Certificate.load(der))
            else:
                certs.append(asn1_x509.Certificate.load(data))
        except Exception as e:
            print(f"[WARN] Could not load cert {fname}: {e}")
    return certs


def get_signer_info(embedded_sig):
    """Extract human-readable signer details from embedded signature."""
    info = {
        "signer_name": "Unknown",
        "organization": None,
        "email": None,
        "cert_valid_from": None,
        "cert_valid_to": None,
        "cert_issuer": None,
        "signing_time": None,
        "field_name": embedded_sig.field_name,
    }
    try:
        cert = embedded_sig.signer_cert
        if cert is None:
            return info
        subject = cert.subject
        for rdn in subject.chosen:
            for atv in rdn:
                oid = atv['type'].dotted
                val = str(atv['value'].chosen) if hasattr(atv['value'], 'chosen') else str(atv['value'])
                if oid == '2.5.4.3':
                    info['signer_name'] = val
                elif oid == '2.5.4.10':
                    info['organization'] = val
                elif oid == '1.2.840.113549.1.9.1':
                    info['email'] = val
        validity = cert['tbs_certificate']['validity']
        info['cert_valid_from'] = validity['not_before'].native.strftime('%d %b %Y') if validity['not_before'].native else None
        info['cert_valid_to'] = validity['not_after'].native.strftime('%d %b %Y') if validity['not_after'].native else None
        issuer = cert.issuer
        for rdn in issuer.chosen:
            for atv in rdn:
                if atv['type'].dotted == '2.5.4.3':
                    info['cert_issuer'] = str(atv['value'].chosen) if hasattr(atv['value'], 'chosen') else str(atv['value'])
        ts = embedded_sig.self_reported_timestamp
        if ts:
            info['signing_time'] = ts.strftime('%d %b %Y, %I:%M %p')
    except Exception as e:
        print(f"[WARN] signer_info extraction error: {e}")
    return info


def validate_pdf_file(pdf_bytes):
    """Core validation logic. Returns a dict with all signature results."""
    result = {
        "has_signatures": False,
        "signature_count": 0,
        "signatures": [],
        "overall_valid": False,
        "error": None,
    }
    try:
        reader = PdfFileReader(io.BytesIO(pdf_bytes), strict=False)
        embedded_sigs = reader.embedded_signatures
        if not embedded_sigs:
            result["error"] = "no_signatures"
            return result
        result["has_signatures"] = True
        result["signature_count"] = len(embedded_sigs)
        trust_roots = load_trust_roots()
        if trust_roots:
            vc = ValidationContext(trust_roots=trust_roots, allow_fetching=True)
        else:
            vc = ValidationContext(allow_fetching=True)
        all_valid = True
        for sig in embedded_sigs:
            signer_info = get_signer_info(sig)
            sig_result = {
                "field_name": signer_info["field_name"],
                "signer_name": signer_info["signer_name"],
                "organization": signer_info["organization"],
                "email": signer_info["email"],
                "cert_valid_from": signer_info["cert_valid_from"],
                "cert_valid_to": signer_info["cert_valid_to"],
                "cert_issuer": signer_info["cert_issuer"],
                "signing_time": signer_info["signing_time"],
                "intact": False,
                "trusted": False,
                "status": "unknown",
                "status_detail": "",
            }
            try:
                status = validate_pdf_signature(sig, signer_validation_context=vc)
                sig_result["intact"] = status.intact
                sig_result["trusted"] = status.trusted
                sig_result["coverage"] = str(status.coverage) if status.coverage else None
                if status.intact and status.trusted:
                    sig_result["status"] = "valid"
                    sig_result["status_detail"] = "Signature is valid and trusted"
                elif status.intact and not status.trusted:
                    sig_result["status"] = "intact_untrusted"
                    sig_result["status_detail"] = "Signature is mathematically intact but the certificate is not in a trusted chain. Install CCA India root certificate."
                    all_valid = False
                elif not status.intact:
                    sig_result["status"] = "invalid"
                    sig_result["status_detail"] = "Signature is INVALID — document may have been modified after signing."
                    all_valid = False
            except Exception as e:
                sig_result["status"] = "error"
                sig_result["status_detail"] = f"Validation error: {str(e)}"
                all_valid = False
            result["signatures"].append(sig_result)
        result["overall_valid"] = all_valid
    except Exception as e:
        result["error"] = str(e)
    return result


# ── SUBSCRIPTION SCAN HELPERS ─────────────────────────────


class PDFPasswordProtectedError(Exception):
    """Raised when a PDF is encrypted and either no password or the wrong password was supplied."""
    pass


# A handful of banks export multi-year statements as one PDF. Table extraction
# is the actual slow part of the free scan (no Claude call happens here), so
# cap how many pages we walk per PDF — recurring charges show up easily within
# this many pages/months, and this keeps one huge upload from stalling the
# whole request for everyone.
MAX_PDF_PAGES = 60


def extract_transactions_from_pdf(pdf_path, password=None):
    """Generic transaction table extraction - works across bank formats."""
    all_rows = []
    try:
        pdf_obj = pdfplumber.open(pdf_path, password=password) if password else pdfplumber.open(pdf_path)
    except (PDFPasswordIncorrect, PDFEncryptionError):
        raise PDFPasswordProtectedError()
    except PdfminerException as e:
        cause = e.__cause__ or (e.args[0] if e.args else None)
        if isinstance(cause, (PDFPasswordIncorrect, PDFEncryptionError)):
            raise PDFPasswordProtectedError()
        err_str = str(e).lower() or str(cause).lower()
        if "password" in err_str or "encrypt" in err_str or "incorrect" in err_str:
            raise PDFPasswordProtectedError() from e
        raise
    except Exception as e:
        err_str = str(e).lower()
        if "password" in err_str or "encrypt" in err_str or "incorrect" in err_str:
            raise PDFPasswordProtectedError() from e
        raise

    with pdf_obj as pdf:
        for page_num, page in enumerate(pdf.pages):
            if page_num >= MAX_PDF_PAGES:
                print(f"[subscription-scan] {pdf_path}: capped at {MAX_PDF_PAGES} pages "
                      f"(PDF has more) — scanning the rest would be slow and recurring "
                      f"charges are already well represented in this range.")
                break
            tables = page.extract_tables()
            for table in tables:
                if not table or len(table) < 2:
                    continue
                header = [str(c).strip().lower() if c else "" for c in table[0]]
                has_date = any('date' in h for h in header)
                has_narration = any(
                    k in cell for cell in header
                    for k in ['narration', 'description', 'particulars', 'details']
                )
                if not (has_date and has_narration):
                    continue
                for row in table[1:]:
                    if row and any(row):
                        all_rows.append(row)
    return all_rows


IMAGE_MEDIA_TYPES = {
    '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
    '.png': 'image/png', '.webp': 'image/webp',
}


class ImageExtractionError(Exception):
    """Raised when Claude vision could not read transactions from an image."""
    pass


def extract_transactions_from_image(image_path, media_type):
    """
    Uses Claude vision to read a bank-statement / UPI-app screenshot photo
    and pull out debit transactions in the same [date, narration, amount, ""]
    row shape that extract_transactions_from_pdf() produces, so it can flow
    through the same classify_statement_rows() pipeline.
    """
    claude_key = os.environ.get("ANTHROPIC_API_KEY")
    if not claude_key:
        raise ImageExtractionError("Server not configured for photo scanning.")

    with open(image_path, "rb") as fh:
        img_b64 = base64.b64encode(fh.read()).decode("utf-8")

    prompt = (
        "This image is a screenshot or photo of an Indian bank statement, UPI app "
        "'manage mandates' screen, or transaction list. Extract every DEBIT / "
        "withdrawal / outgoing transaction visible (ignore credits/deposits/incoming). "
        "For each one give: date (as shown), narration/merchant text exactly as shown, "
        "and amount (a plain number, no currency symbol or commas). "
        "Output ONLY a valid JSON array, no markdown, no preamble, like: "
        '[{"date": "01/06/2026", "narration": "ACH D-NETFLIX", "amount": 649}]. '
        "If you cannot find any transactions, output []."
    )

    payload = json.dumps({
        "model": "claude-sonnet-4-6",
        "max_tokens": 2048,
        "temperature": 0,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": img_b64}},
                {"type": "text", "text": prompt}
            ]
        }]
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "x-api-key": claude_key,
            "anthropic-version": "2023-06-01"
        },
        method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            result = json.loads(resp.read().decode("utf-8"))
        raw = result["content"][0]["text"]
        clean = raw.replace("```json", "").replace("```", "").strip()
        parsed = json.loads(clean)
    except Exception as e:
        print(f"extract_transactions_from_image error: {e}")
        raise ImageExtractionError("Could not read transactions from this photo. Try a clearer, well-lit screenshot.")

    rows = []
    for item in parsed:
        date_val = str(item.get("date", "")).strip()
        narration = str(item.get("narration", "")).strip()
        amount = item.get("amount", "")
        if not date_val or not narration:
            continue
        rows.append([date_val, narration, str(amount), ""])
    return rows


def parse_statement_date(s):
    s = s.strip()
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y", "%d %b %Y", "%d-%b-%Y"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def parse_statement_amount(s):
    if not s:
        return 0.0
    s = re.sub(r'[^\d.]', '', s)
    try:
        return float(s) if s else 0.0
    except ValueError:
        return 0.0


def merchant_signature(narration):
    s = narration.upper()
    s = re.sub(r'\b\d{4,}\b', '', s)
    s = re.sub(r'-\d+$', '', s)
    s = re.sub(r'\s+', ' ', s).strip()
    return s


def classify_statement_rows(raw_rows):
    txns = []
    for row in raw_rows:
        if len(row) < 4:
            continue
        date_str, narration = row[0], row[1]
        withdrawal = parse_statement_amount(row[2]) if len(row) > 2 else 0
        d = parse_statement_date(date_str)
        if not d or not narration or withdrawal <= 0:
            continue
        txns.append({
            "date": d,
            "narration": narration.strip(),
            "amount": withdrawal,
            "signature": merchant_signature(narration),
        })
    return txns


SUBSCRIPTION_HINTS = [
    'netflix', 'spotify', 'hotstar', 'prime', 'youtube', 'google play',
    'playstore', 'truecaller', 'twitter', ' x premium', 'zee5', 'sonyliv',
    'jiocinema', 'apple', 'icloud', 'microsoft', 'adobe', 'canva',
    'subscription', 'autopay', 'ach d', 'sip', 'mandate', 'insurance',
    'premium', 'membership', 'gym', 'lic ', 'mutual fund'
]
NOISE_HINTS = [
    'swiggy', 'zomato', 'atm wdl', 'amazon retail', 'flipkart',
    'uber', 'ola', 'irctc', 'fuel', 'petrol', 'grocery', 'bigbasket'
]


def detect_recurring_charges(txns, amount_tolerance=0.05):
    groups = defaultdict(list)
    for t in txns:
        groups[t["signature"]].append(t)

    results = []
    for sig, items in groups.items():
        if len(items) < 2:
            continue
        items.sort(key=lambda x: x["date"])
        amounts = [i["amount"] for i in items]
        avg_amount = sum(amounts) / len(amounts)
        if avg_amount == 0:
            continue
        if not all(abs(a - avg_amount) / avg_amount <= amount_tolerance for a in amounts):
            continue

        intervals = [(items[i]["date"] - items[i-1]["date"]).days for i in range(1, len(items))]
        avg_interval = sum(intervals) / len(intervals) if intervals else 0
        interval_variance = (max(intervals) - min(intervals)) if intervals else 999

        frequency = None
        if 25 <= avg_interval <= 35 and interval_variance <= 6:
            frequency = "monthly"
        elif 80 <= avg_interval <= 100 and interval_variance <= 10:
            frequency = "quarterly"
        elif 350 <= avg_interval <= 380 and interval_variance <= 15:
            frequency = "yearly"
        if frequency is None:
            continue

        sig_lower = sig.lower()
        is_known_subscription = any(h in sig_lower for h in SUBSCRIPTION_HINTS)
        is_known_noise = any(h in sig_lower for h in NOISE_HINTS)
        if is_known_noise and not is_known_subscription:
            continue
        if len(items) < 3 and not is_known_subscription:
            continue

        multiplier = {"monthly": 12, "quarterly": 4, "yearly": 1}.get(frequency, 1)
        annual_cost = round(avg_amount * multiplier, 2)

        results.append({
            "narration_sample": items[-1]["narration"],
            "amount": round(avg_amount, 2),
            "occurrences": len(items),
            "frequency": frequency,
            "first_seen": items[0]["date"].strftime("%d %b %Y"),
            "last_seen": items[-1]["date"].strftime("%d %b %Y"),
            "annual_cost": annual_cost,
            "confidence": "high" if is_known_subscription else "medium",
        })

    results.sort(key=lambda x: x["annual_cost"], reverse=True)
    return results


def guess_payment_method(narration):
    """Heuristic fallback so every item always has a payment_method, even if Claude's
    classification is missing/unparseable."""
    s = narration.upper()
    if 'NACH' in s or re.search(r'\bACH\b', s):
        return 'nach'
    if 'UPI' in s or 'MANDATE' in s:
        return 'upi'
    if re.search(r'\bXX+\d{2,4}\b', s) or 'CARD' in s:
        return 'card'
    return 'other'


def identify_merchants_claude(recurring_list):
    """
    Uses ANTHROPIC_API_KEY to identify merchant narrations via Claude,
    same urllib.request pattern as the rest of this file (no SDK dependency).

    Returns (enriched_list, ai_failed) — ai_failed is True when the Claude
    call itself failed or its response didn't parse, so the caller can
    surface a visible warning instead of silently shipping an "Unknown"
    report to a paying customer.
    """
    claude_key = os.environ.get("ANTHROPIC_API_KEY")
    if not claude_key or not recurring_list:
        fallback = [
            {**r, "identified_as": "Unknown - check manually",
             "category": "Unknown",
             "how_to_cancel": "Check NPCI UPI Autopay portal or your bank app",
             "payment_method": guess_payment_method(r["narration_sample"])}
            for r in recurring_list
        ]
        return fallback, bool(recurring_list) and not claude_key

    txn_summaries = [
        {"narration": r["narration_sample"], "amount": r["amount"], "frequency": r["frequency"]}
        for r in recurring_list
    ]
    prompt = f"""You are helping an Indian user understand recurring bank charges auto-detected from their statement.

Rules:
- Indian context: UPI/card/ACH narrations from Indian bank statements
- "ARHA MEDIA" = Aha (Telugu/Tamil OTT app), generic "playstore" VPAs = Google Play Store app billing, "ACH D-NETFLIX" = Netflix, etc.
- If unclear, say "Unclear - check [merchant] directly" rather than guessing
- payment_method must be exactly one of: "upi" (UPI AutoPay / VPA mandate), "card" (debit/credit card autopay or standing instruction), "nach" (NACH/ACH bank mandate, typically SIPs/insurance/EMIs), "other" (can't tell)
- how_to_cancel should be a short, specific one-line instruction naming where to go (e.g. "NPCI mandate portal" for upi, "Netbanking > Manage Standing Instructions" for card)
- Output ONLY valid JSON array, no markdown, no preamble

Transactions:
{json.dumps(txn_summaries)}

Output format:
[{{"narration": "...", "identified_as": "...", "category": "OTT/Streaming|Telecom|Cloud/Software|Insurance|Investment SIP|Unknown|Other", "payment_method": "upi|card|nach|other", "how_to_cancel": "short instruction"}}]"""

    payload = json.dumps({
        "model": "claude-sonnet-4-6",
        "max_tokens": 4000,
        "temperature": 0.2,
        "messages": [{"role": "user", "content": prompt}]
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "x-api-key": claude_key,
            "anthropic-version": "2023-06-01"
        },
        method="POST"
    )
    ai_failed = False
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            result = json.loads(resp.read().decode("utf-8"))
        raw = result["content"][0]["text"]
        clean = raw.replace("```json", "").replace("```", "").strip()
        identifications = json.loads(clean)
    except Exception as e:
        print(f"identify_merchants_claude error: {e}")
        identifications = []
        ai_failed = True

    id_map = {i["narration"]: i for i in identifications}

    enriched = []
    for r in recurring_list:
        match = id_map.get(r["narration_sample"], {})
        payment_method = match.get("payment_method")
        if payment_method not in ("upi", "card", "nach", "other"):
            payment_method = guess_payment_method(r["narration_sample"])
        enriched.append({
            **r,
            "identified_as": match.get("identified_as", "Unknown - check manually"),
            "category": match.get("category", "Unknown"),
            "how_to_cancel": match.get("how_to_cancel", "Check NPCI UPI Autopay or your bank app"),
            "payment_method": payment_method,
        })
    return enriched, ai_failed


# ── RUPEE SURPRISE (₹1 scratch-card message generator) ──────
RUPEE_SURPRISE_CATEGORIES = [
    'Encouragement', 'Kindness', 'Confidence', 'Happiness', 'Funny',
    'Curiosity', 'Mini Challenge'
]
RUPEE_SURPRISE_FALLBACK = [
    {"cat": "Encouragement", "title": "KEEP GOING", "body": "You are stronger than you think."},
    {"cat": "Happiness", "title": "JOY", "body": "Your word today: joy."},
    {"cat": "Kindness", "title": "ONE SMILE", "body": "Today's mission: make one person smile."},
]


def generate_rupee_surprise_message(avoid_titles):
    """
    Uses ANTHROPIC_API_KEY to write one fresh scratch-card message, same
    urllib.request pattern as the rest of this file. Only ever called after
    a verified ₹1 Razorpay payment. Falls back to a small static list if
    the Claude call fails, so a paying user is never shown a blank card.
    """
    import random
    claude_key = os.environ.get("ANTHROPIC_API_KEY")
    if not claude_key:
        return random.choice(RUPEE_SURPRISE_FALLBACK), True

    category = random.choice(RUPEE_SURPRISE_CATEGORIES)
    avoid_str = ", ".join(avoid_titles[-20:]) if avoid_titles else "(none yet)"
    prompt = f"""You write short "scratch card" surprise messages for a ₹1 novelty website in India.

Write ONE new message in the category: {category}.

Rules:
- "title": 1-4 words, punchy, ALL CAPS (like a scratch-card headline).
- "body": one warm, plain-English sentence, under 20 words, no clichés, no emojis, no hashtags.
- Never mention money, prizes, winning, cash, luck, gambling, or investments.
- Make it feel human and specific, not generic.
- Do not repeat or closely resemble any of these already-shown titles: {avoid_str}

Respond with ONLY valid JSON, no markdown, no explanation:
{{"cat": "{category}", "title": "...", "body": "..."}}"""

    payload = json.dumps({
        "model": "claude-sonnet-4-6",
        "max_tokens": 200,
        "temperature": 1,
        "messages": [{"role": "user", "content": prompt}]
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "x-api-key": claude_key,
            "anthropic-version": "2023-06-01"
        },
        method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read().decode("utf-8"))
        raw = result["content"][0]["text"]
        clean = raw.replace("```json", "").replace("```", "").strip()
        parsed = json.loads(clean)
        if not parsed.get("title") or not parsed.get("body"):
            raise ValueError("Malformed message JSON")
        return {
            "cat": parsed.get("cat", category),
            "title": str(parsed["title"])[:40],
            "body": str(parsed["body"])[:160],
        }, False
    except Exception as e:
        print(f"generate_rupee_surprise_message error: {e}")
        return random.choice(RUPEE_SURPRISE_FALLBACK), True


RUPEE_SURPRISE_PRICE_PAISE = 100  # ₹1 — hardcoded, never trust client


@app.route("/api/create-rupee-surprise-order", methods=["POST", "OPTIONS"])
def create_rupee_surprise_order():
    """Matches the existing create_subscription_scan_order() pattern exactly."""
    if request.method == "OPTIONS":
        return "", 200
    try:
        order = rzp.order.create({
            "amount": RUPEE_SURPRISE_PRICE_PAISE,
            "currency": "INR",
            "receipt": f"rupeesurprise_{os.urandom(4).hex()}",
        })
        return jsonify({
            "order_id": order["id"],
            "amount": order["amount"],
            "currency": order["currency"],
            "razorpay_key": os.environ.get("RAZORPAY_KEY_ID")
        })
    except Exception as e:
        print(f"create-rupee-surprise-order error: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/verify-rupee-surprise-payment", methods=["POST", "OPTIONS"])
def verify_rupee_surprise_payment():
    """
    Matches the existing verify_subscription_payment() HMAC pattern exactly.
    Once the ₹1 payment is verified, generates the scratch-card message via
    Claude and returns it in the same response — so the frontend never shows
    a scratch card until a real, verified payment has happened.
    """
    if request.method == "OPTIONS":
        return "", 200
    data = request.get_json(silent=True) or {}
    order_id = data.get("razorpay_order_id")
    payment_id = data.get("razorpay_payment_id")
    signature = data.get("razorpay_signature")
    avoid_titles = data.get("avoid") or []
    if not all([order_id, payment_id, signature]):
        return jsonify({"success": False, "error": "Missing required fields."}), 400

    body = f"{order_id}|{payment_id}"
    expected = hmac.new(
        os.environ.get("RAZORPAY_KEY_SECRET", "").encode(),
        body.encode(),
        hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(str(expected), str(signature)):
        return jsonify({"success": False, "error": "Payment verification failed."}), 400

    message, ai_failed = generate_rupee_surprise_message(avoid_titles)
    response = {
        "success": True,
        "cat": message["cat"],
        "title": message["title"],
        "body": message["body"],
        "payment_id": payment_id,
    }
    if ai_failed:
        response["warning"] = "Payment succeeded — showing one of our classic surprises this time."
    return jsonify(response)


# ── EMBED HTML ────────────────────────────────────────────
EMBED_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>PDF Digital Signature Validator - Free | SalaryBit</title>
<style>
* { box-sizing: border-box; margin: 0; padding: 0; }
body { font-family: 'Segoe UI', Arial, sans-serif; background: #f5f7fa; color: #222; min-height: 100vh; }
header { background: linear-gradient(135deg, #1a237e, #283593); color: #fff; padding: 28px 20px 22px; text-align: center; }
header h1 { font-size: 1.45rem; margin-bottom: 6px; }
header p { font-size: 0.93rem; opacity: 0.88; }
.badge { display: inline-block; background: #43a047; color: #fff; font-size: 0.75rem; font-weight: 700; padding: 3px 12px; border-radius: 20px; margin-top: 10px; text-transform: uppercase; }
.container { max-width: 700px; margin: 0 auto; padding: 28px 16px 60px; }
.upload-zone { border: 2.5px dashed #9fa8da; border-radius: 14px; background: #fff; padding: 40px 20px; text-align: center; cursor: pointer; transition: border-color 0.2s, background 0.2s; margin-bottom: 20px; }
.upload-zone:hover, .upload-zone.dragover { border-color: #3949ab; background: #f0f2ff; }
.upload-icon { font-size: 3rem; margin-bottom: 12px; }
.upload-zone h2 { font-size: 1.1rem; color: #1a237e; margin-bottom: 8px; }
.upload-zone p { font-size: 0.88rem; color: #666; margin-bottom: 4px; }
.file-name { margin-top: 14px; font-size: 0.9rem; font-weight: 600; color: #3949ab; }
.btn-file { display: inline-block; margin-top: 16px; padding: 10px 28px; background: #3949ab; color: #fff; border-radius: 6px; font-size: 0.95rem; font-weight: 600; cursor: pointer; border: none; }
.btn-validate { width: 100%; padding: 14px; background: #1a237e; color: #fff; border: none; border-radius: 8px; font-size: 1rem; font-weight: 700; cursor: pointer; transition: background 0.2s; margin-bottom: 20px; }
.btn-validate:hover { background: #283593; }
.btn-validate:disabled { background: #9fa8da; cursor: not-allowed; }
#results { display: none; }
.overall-banner { border-radius: 10px; padding: 18px 20px; margin-bottom: 20px; display: flex; align-items: center; gap: 14px; }
.overall-banner.valid { background: #e8f5e9; border: 2px solid #43a047; }
.overall-banner.invalid { background: #fce4ec; border: 2px solid #e53935; }
.overall-banner.warning { background: #fff8e1; border: 2px solid #f9a825; }
.overall-icon { font-size: 2.2rem; }
.overall-text h3 { font-size: 1.05rem; margin-bottom: 4px; }
.overall-text p { font-size: 0.88rem; color: #555; }
.sig-card { background: #fff; border-radius: 10px; box-shadow: 0 2px 10px rgba(0,0,0,0.07); padding: 20px 22px; margin-bottom: 16px; }
.sig-card h4 { font-size: 0.95rem; color: #1a237e; margin-bottom: 14px; padding-bottom: 8px; border-bottom: 1.5px solid #e8eaf6; }
.sig-status { display: inline-flex; align-items: center; gap: 6px; font-weight: 700; font-size: 0.95rem; padding: 6px 14px; border-radius: 20px; margin-bottom: 14px; }
.sig-status.valid { background: #e8f5e9; color: #2e7d32; }
.sig-status.intact_untrusted { background: #fff8e1; color: #e65100; }
.sig-status.invalid { background: #fce4ec; color: #c62828; }
.sig-status.error { background: #f5f5f5; color: #555; }
.sig-detail-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
.sig-detail { font-size: 0.85rem; }
.sig-detail .label { color: #888; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.5px; margin-bottom: 2px; }
.sig-detail .val { font-weight: 600; color: #222; word-break: break-word; }
.status-detail-msg { margin-top: 12px; font-size: 0.88rem; background: #f5f7fa; border-radius: 6px; padding: 10px 14px; color: #444; }
.no-sig-box { background: #fff; border-radius: 10px; border: 2px solid #e0e0e0; padding: 30px; text-align: center; color: #666; }
.no-sig-box .icon { font-size: 2.5rem; margin-bottom: 10px; }
.loading { text-align: center; padding: 30px; display: none; }
.spinner { width: 40px; height: 40px; margin: 0 auto 14px; border: 4px solid #e8eaf6; border-top-color: #1a237e; border-radius: 50%; animation: spin 0.8s linear infinite; }
@keyframes spin { to { transform: rotate(360deg); } }
.reset-btn { background: none; border: 1.5px solid #9fa8da; color: #3949ab; padding: 8px 20px; border-radius: 6px; cursor: pointer; font-size: 0.88rem; margin-top: 10px; }
.reset-btn:hover { background: #e8eaf6; }
.privacy-note { text-align: center; font-size: 0.8rem; color: #888; margin-top: 20px; }
footer { background: #1a237e; color: #cfd8dc; text-align: center; padding: 16px; font-size: 0.85rem; margin-top: 40px; }
footer a { color: #90caf9; text-decoration: none; }
@media(max-width:500px) { header h1 { font-size: 1.15rem; } .sig-detail-grid { grid-template-columns: 1fr; } }
</style>
</head>
<body>
<header>
  <h1>PDF Digital Signature Validator</h1>
  <p>Instantly check if signatures in any PDF are valid and trusted</p>
  <span class="badge">Free - Private - No Registration - Works for Form 16, ITR, GST and more</span>
</header>
<div class="container">
  <div id="uploader">
    <div class="upload-zone" id="dropZone">
      <div class="upload-icon">&#128196;</div>
      <h2>Drop your PDF here</h2>
      <p>Form 16 - ITR Acknowledgement - GST Certificate - Property Documents - Any signed PDF</p>
      <p>Max 10MB - PDF only</p>
      <button class="btn-file" onclick="document.getElementById('pdfInput').click()">Browse File</button>
      <input type="file" id="pdfInput" accept=".pdf" style="display:none">
      <div class="file-name" id="fileName"></div>
    </div>
    <button class="btn-validate" id="validateBtn" disabled onclick="validateFile()">Validate Signature</button>
    <p class="privacy-note">Your file is processed on-server and immediately discarded. Nothing is stored.</p>
  </div>
  <div class="loading" id="loading">
    <div class="spinner"></div>
    <p style="color:#555;">Validating signature chain...</p>
  </div>
  <div id="results"></div>
</div>
<footer>
  <p>2026 <a href="https://salarybit.in">SalaryBit.in</a> - Free personal finance and tax tools for India</p>
</footer>
<script>
var pdfInput = document.getElementById('pdfInput');
var validateBtn = document.getElementById('validateBtn');
var fileName = document.getElementById('fileName');
var dropZone = document.getElementById('dropZone');
var resultsDiv = document.getElementById('results');
var loadingDiv = document.getElementById('loading');
var uploaderDiv = document.getElementById('uploader');
var selectedFile = null;

pdfInput.addEventListener('change', function() {
  if (pdfInput.files[0]) selectFile(pdfInput.files[0]);
});

dropZone.addEventListener('dragover', function(e) { e.preventDefault(); dropZone.classList.add('dragover'); });
dropZone.addEventListener('dragleave', function() { dropZone.classList.remove('dragover'); });
dropZone.addEventListener('drop', function(e) {
  e.preventDefault(); dropZone.classList.remove('dragover');
  if (e.dataTransfer.files[0]) selectFile(e.dataTransfer.files[0]);
});

function selectFile(file) {
  if (!file.name.toLowerCase().endsWith('.pdf')) { alert('Please select a PDF file.'); return; }
  selectedFile = file;
  fileName.textContent = file.name + ' (' + (file.size / 1024).toFixed(1) + ' KB)';
  validateBtn.disabled = false;
}

function validateFile() {
  if (!selectedFile) return;
  uploaderDiv.style.display = 'none';
  loadingDiv.style.display = 'block';
  resultsDiv.style.display = 'none';
  var formData = new FormData();
  formData.append('pdf', selectedFile);
  fetch('/validate-signature', { method: 'POST', body: formData })
    .then(function(response) { return response.json(); })
    .then(function(data) { renderResults(data); })
    .catch(function(err) { renderError('Network error. Please try again.'); })
    .finally(function() { loadingDiv.style.display = 'none'; });
}

function renderResults(data) {
  resultsDiv.style.display = 'block';
  var html = '';
  if (data.error === 'no_signatures') {
    html = '<div class="no-sig-box"><div class="icon">&#128275;</div><h3 style="margin-bottom:8px;color:#444;">No Digital Signatures Found</h3><p>This PDF does not contain any embedded digital signatures.</p></div>';
  } else if (data.error) {
    html = '<div class="no-sig-box"><div class="icon">&#9888;</div><h3 style="margin-bottom:8px;color:#c62828;">Could Not Read PDF</h3><p>' + escHtml(data.error) + '</p></div>';
  } else {
    var bannerClass, bannerIcon, bannerTitle, bannerMsg;
    if (data.overall_valid) {
      bannerClass = 'valid'; bannerIcon = '&#9989;';
      bannerTitle = 'All Signatures Valid';
      bannerMsg = data.signature_count + ' signature(s) found - all intact and trusted.';
    } else {
      var hasIntact = false;
      for (var i = 0; i < data.signatures.length; i++) {
        if (data.signatures[i].status === 'intact_untrusted') { hasIntact = true; break; }
      }
      if (hasIntact) {
        bannerClass = 'warning'; bannerIcon = '&#9888;&#65039;';
        bannerTitle = 'Signature Intact but Certificate Not Trusted';
        bannerMsg = 'The document has not been altered, but the signing authority certificate is not trusted on this server. The signature itself is mathematically valid.';
      } else {
        bannerClass = 'invalid'; bannerIcon = '&#10060;';
        bannerTitle = 'Signature Invalid';
        bannerMsg = 'One or more signatures are invalid. The document may have been tampered with after signing.';
      }
    }
    html += '<div class="overall-banner ' + bannerClass + '"><div class="overall-icon">' + bannerIcon + '</div><div class="overall-text"><h3>' + bannerTitle + '</h3><p>' + bannerMsg + '</p></div></div>';
    for (var j = 0; j < data.signatures.length; j++) {
      var sig = data.signatures[j];
      var statusLabels = { valid: 'Valid and Trusted', intact_untrusted: 'Intact - Certificate Untrusted', invalid: 'Invalid', error: 'Could Not Validate' };
      var statusLabel = statusLabels[sig.status] || sig.status;
      html += '<div class="sig-card"><h4>Signature ' + (j+1) + (sig.field_name ? ' - Field: ' + escHtml(sig.field_name) : '') + '</h4>';
      html += '<div class="sig-status ' + sig.status + '">' + statusLabel + '</div>';
      html += '<div class="sig-detail-grid">';
      html += sigDetail('Signer', sig.signer_name);
      if (sig.organization) html += sigDetail('Organisation', sig.organization);
      if (sig.email) html += sigDetail('Email', sig.email);
      if (sig.signing_time) html += sigDetail('Signed On', sig.signing_time);
      if (sig.cert_issuer) html += sigDetail('Issued By', sig.cert_issuer);
      if (sig.cert_valid_from && sig.cert_valid_to) html += sigDetail('Certificate Valid', sig.cert_valid_from + ' to ' + sig.cert_valid_to);
      html += '</div>';
      html += '<div class="status-detail-msg">' + escHtml(sig.status_detail) + '</div></div>';
    }
  }
  html += '<div style="text-align:center;margin-top:20px;"><button class="reset-btn" onclick="resetTool()">Validate Another PDF</button></div>';
  resultsDiv.innerHTML = html;
}

function sigDetail(label, val) {
  if (!val) return '';
  return '<div class="sig-detail"><div class="label">' + label + '</div><div class="val">' + escHtml(String(val)) + '</div></div>';
}

function renderError(msg) {
  resultsDiv.style.display = 'block';
  resultsDiv.innerHTML = '<div class="no-sig-box"><div class="icon">&#9888;</div><h3 style="margin-bottom:8px;color:#c62828;">Error</h3><p>' + escHtml(msg) + '</p><button class="reset-btn" onclick="resetTool()" style="margin-top:16px;">Try Again</button></div>';
}

function escHtml(str) {
  return String(str).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}

function resetTool() {
  selectedFile = null;
  fileName.textContent = '';
  validateBtn.disabled = true;
  pdfInput.value = '';
  resultsDiv.style.display = 'none';
  resultsDiv.innerHTML = '';
  uploaderDiv.style.display = 'block';
}
</script>
</body>
</html>"""


@app.route('/qr-decoder', methods=['GET'])
def qr_decoder_page():
    html_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'qr-decoder.html')
    with open(html_path, 'r', encoding='utf-8') as f:
        content_html = f.read()
    return Response(content_html, mimetype='text/html')


# ── CREATE ORDER ──────────────────────────────────────────
@app.route("/api/create-order", methods=["POST", "OPTIONS"])
def create_order():
    if request.method == "OPTIONS":
        return "", 200
    try:
        order = rzp.order.create({
            "amount": 2900,  # Rs 29 (deterministic QR decode, no AI cost)
            "currency": "INR",
            "receipt": f"qr_{os.urandom(4).hex()}",
        })
        return jsonify({
            "order_id": order["id"],
            "amount": order["amount"],
            "currency": order["currency"],
            "razorpay_key": os.environ.get("RAZORPAY_KEY_ID")
        })
    except Exception as e:
        print(f"create-order error: {e}")
        return jsonify({"error": str(e)}), 500


# ── VERIFY PAYMENT + DECODE QR ───────────────────────────
@app.route("/api/verify-and-decode", methods=["POST", "OPTIONS"])
def verify_and_decode():
    if request.method == "OPTIONS":
        return "", 200
    order_id   = request.form.get("razorpay_order_id")
    payment_id = request.form.get("razorpay_payment_id")
    signature  = request.form.get("razorpay_signature")
    pdf_file   = request.files.get("pdf")
    if not all([order_id, payment_id, signature, pdf_file]):
        return jsonify({"success": False, "error": "Missing required fields."}), 400
    body = f"{order_id}|{payment_id}"
    expected = hmac.new(
        os.environ.get("RAZORPAY_KEY_SECRET", "").encode(),
        body.encode(),
        hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(str(expected), str(signature)):
        return jsonify({"success": False, "error": "Payment verification failed."}), 400
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
        pdf_path = tmp.name
        pdf_file.save(pdf_path)
    try:
        results = decode_qr_from_pdf(pdf_path)
    finally:
        try:
            os.unlink(pdf_path)
        except:
            pass
    if not results:
        return jsonify({"success": False, "error": "No QR code found in this PDF. A refund will be processed within 24 hours."})
    return jsonify({"success": True, "qr_strings": results, "count": len(results)})


# ── QR DECODE LOGIC ───────────────────────────────────────
def decode_qr_from_pdf(pdf_path):
    # Skip images larger than 500x500 — those are property photos, not QR
    # codes. Loading + upscaling a large photo up to 12x is what previously
    # caused a SIGKILL OOM crash on Railway, silently losing the request
    # after payment had already succeeded.
    MAX_PIXELS = 500 * 500
    MIN_SIZE = 50

    doc = fitz.open(pdf_path)
    results = []
    seen = set()
    for page_num in range(doc.page_count):
        page = doc[page_num]
        img_list = page.get_images(full=True)
        for img_info in img_list:
            xref = img_info[0]
            try:
                base_img = doc.extract_image(xref)
                iw = base_img["width"]
                ih = base_img["height"]
                if iw * ih > MAX_PIXELS or iw < MIN_SIZE or ih < MIN_SIZE:
                    continue
                img = Image.open(io.BytesIO(base_img["image"]))
                decoded = None
                for scale in [1, 4, 8, 12]:
                    w = min(img.width * scale, 1200)
                    h = min(img.height * scale, 1200)
                    scaled = img.resize((w, h), Image.NEAREST)
                    found = decode(scaled)
                    del scaled
                    if found:
                        decoded = found[0].data.decode("utf-8", errors="replace")
                        break
                del img
                if decoded and "+++" in decoded and decoded not in seen:
                    seen.add(decoded)
                    parts = decoded.split("+++", 1)
                    results.append({"value": decoded, "doc_number": parts[0], "page": page_num + 1, "label": f"Page {page_num + 1}"})
            except Exception as e:
                print(f"Image decode error page {page_num + 1}: {e}")
                continue
    doc.close()
    return results


# ── FOOTBALL PROXY ────────────────────────────────────────
@app.route('/api/football')
def football_proxy():
    endpoint = request.args.get('endpoint', '')
    if not endpoint:
        return jsonify({'error': 'No endpoint'}), 400
    r = http_requests.get(
        f'https://api.football-data.org/v4{endpoint}',
        headers={'X-Auth-Token': '2c749c3fe0504fd8859b82035a268f47'},
        timeout=10
    )
    return jsonify(r.json())


# ── FIFA PAGE ─────────────────────────────────────────────
@app.route('/fifa-2026')
def fifa():
    html_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fifa-2026.html')
    with open(html_path, 'r', encoding='utf-8') as f:
        content_html = f.read()
    return Response(content_html, mimetype='text/html')


# ── PDF SIGNATURE VALIDATOR ───────────────────────────────
@app.route('/validate-signature', methods=['GET'])
def validate_signature_page():
    # FIXED: Use Response() instead of render_template_string() to prevent
    # Jinja2 from misinterpreting JavaScript curly braces as template variables,
    # which caused the "Uncaught SyntaxError: Unexpected identifier" error.
    return Response(EMBED_HTML, mimetype='text/html')


@app.route('/validate-signature', methods=['POST'])
def validate_signature():
    if 'pdf' not in request.files:
        return jsonify({"error": "No file uploaded. Send PDF as 'pdf' field."}), 400
    f = request.files['pdf']
    if not f.filename.lower().endswith('.pdf'):
        return jsonify({"error": "Only PDF files are supported."}), 400
    pdf_bytes = f.read()
    if len(pdf_bytes) == 0:
        return jsonify({"error": "Uploaded file is empty."}), 400
    result = validate_pdf_file(pdf_bytes)
    result["filename"] = f.filename
    result["file_size_kb"] = round(len(pdf_bytes) / 1024, 1)
    return jsonify(result)


# ── SUBSCRIPTION LEAK FINDER ──────────────────────────────

SUBSCRIPTION_SCAN_PRICE_PAISE = 4900  # Rs 49 (useful insight, lower urgency than PF/PAN)

# In-memory cache: scan_id -> {"recurring": [...], "ts": epoch_seconds}
# Holds the (already-detected, not-yet-AI-identified) recurring charge list
# between the free scan and the paid unlock, so unlock is a single fast
# Claude call instead of re-parsing the statement.
_SUBSCRIPTION_SCAN_CACHE = {}
_SCAN_CACHE_TTL = 1800  # 30 minutes


def _scan_cache_put(recurring_list):
    _scan_cache_gc()
    scan_id = uuid.uuid4().hex
    _SUBSCRIPTION_SCAN_CACHE[scan_id] = {"recurring": recurring_list, "ts": _time.time()}
    return scan_id


def _scan_cache_pop(scan_id):
    entry = _SUBSCRIPTION_SCAN_CACHE.pop(scan_id, None)
    if not entry:
        return None
    if _time.time() - entry["ts"] > _SCAN_CACHE_TTL:
        return None
    return entry["recurring"]


def _scan_cache_gc():
    now = _time.time()
    expired = [k for k, v in _SUBSCRIPTION_SCAN_CACHE.items() if now - v["ts"] > _SCAN_CACHE_TTL]
    for k in expired:
        _SUBSCRIPTION_SCAN_CACHE.pop(k, None)


# ── GENERIC CLAUDE PROXY (for client-side AI tools like MF Analyzer Bot) ──
_claude_proxy_hits = defaultdict(list)
CLAUDE_PROXY_LIMIT = 20       # max requests
CLAUDE_PROXY_WINDOW = 3600    # per hour, per IP

@app.route('/api/claude-proxy', methods=['POST', 'OPTIONS'])
def claude_proxy():
    if request.method == "OPTIONS":
        return "", 200

    claude_key = os.environ.get("ANTHROPIC_API_KEY")
    if not claude_key:
        return jsonify({"error": "Server not configured. Missing ANTHROPIC_API_KEY."}), 500

    ip = request.headers.get('X-Forwarded-For', request.remote_addr or 'unknown').split(',')[0].strip()
    now = _time.time()
    hits = _claude_proxy_hits[ip]
    hits[:] = [t for t in hits if now - t < CLAUDE_PROXY_WINDOW]
    if len(hits) >= CLAUDE_PROXY_LIMIT:
        return jsonify({"error": "Rate limit reached. Please try again later."}), 429
    hits.append(now)

    body = request.get_json(silent=True) or {}
    messages = body.get("messages")
    if not messages:
        return jsonify({"error": "Missing messages in request body"}), 400

    requested_max_tokens = min(int(body.get("max_tokens") or 1000), 8000)

    # Calls above this threshold are the paid analysis/report generations
    # (MF Analyzer's CAS analysis + Wealth Report). The free chat feature
    # only ever requests 1000, so it's unaffected. Previously this proxy had
    # no payment check at all for these — anyone could call it directly and
    # get the paid output without ever paying.
    FREE_TIER_MAX_TOKENS = 1200
    if requested_max_tokens > FREE_TIER_MAX_TOKENS:
        order_id = body.get("razorpay_order_id")
        payment_id = body.get("razorpay_payment_id")
        signature = body.get("razorpay_signature")
        if not all([order_id, payment_id, signature]):
            return jsonify({"error": "Payment verification required for this request."}), 402
        expected = hmac.new(
            os.environ.get("RAZORPAY_KEY_SECRET", "").encode(),
            f"{order_id}|{payment_id}".encode(),
            hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(str(expected), str(signature)):
            return jsonify({"error": "Payment verification failed."}), 402

    payload = json.dumps({
        "model": body.get("model") or "claude-sonnet-4-6",
        "max_tokens": requested_max_tokens,
        "messages": messages
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "x-api-key": claude_key,
            "anthropic-version": "2023-06-01"
        },
        method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            result = json.loads(resp.read().decode("utf-8"))
        return jsonify(result)
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="ignore")
        print(f"claude_proxy upstream error {e.code}: {err_body}")
        return jsonify({"error": "Upstream error"}), e.code
    except Exception as e:
        print(f"claude_proxy error: {e}")
        return jsonify({"error": str(e)}), 500


# ── MF ANALYZER BOT — CREATE ORDER ────────────────────────
MF_REPORT_AMOUNT = 24900  # Rs 249 one-time full report (deepest/most valuable AI report)

@app.route("/api/create-mf-order", methods=["POST", "OPTIONS"])
def create_mf_order():
    if request.method == "OPTIONS":
        return "", 200
    try:
        order = rzp.order.create({
            "amount": MF_REPORT_AMOUNT,  # never trust client amount
            "currency": "INR",
            "receipt": f"mf_report_{os.urandom(4).hex()}",
        })
        return jsonify({
            "order_id": order["id"],
            "amount": order["amount"],
            "currency": order["currency"],
            "razorpay_key": os.environ.get("RAZORPAY_KEY_ID")
        })
    except Exception as e:
        print(f"create-mf-order error: {e}")
        return jsonify({"error": str(e)}), 500


# ── MF ANALYZER BOT — VERIFY PAYMENT ──────────────────────
@app.route("/api/verify-mf-payment", methods=["POST", "OPTIONS"])
def verify_mf_payment():
    """Matches existing verify_and_decode() HMAC pattern exactly."""
    if request.method == "OPTIONS":
        return "", 200
    data = request.get_json(silent=True) or {}
    order_id = data.get("razorpay_order_id")
    payment_id = data.get("razorpay_payment_id")
    signature = data.get("razorpay_signature")
    if not all([order_id, payment_id, signature]):
        return jsonify({"success": False, "error": "Missing required fields."}), 400

    body = f"{order_id}|{payment_id}"
    expected = hmac.new(
        os.environ.get("RAZORPAY_KEY_SECRET", "").encode(),
        body.encode(),
        hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(str(expected), str(signature)):
        return jsonify({"success": False, "error": "Payment verification failed."}), 400

    return jsonify({"success": True})


def _process_statement_file(file_storage, pdf_password):
    """
    Save one uploaded file to disk and extract its rows. Designed to run inside
    a worker thread so multiple files — especially photos, which each need a
    network round-trip to Claude vision — are processed concurrently instead
    of one after another, which is what used to make multi-file scans slow.
    Returns a dict describing the outcome; never raises.
    """
    filename = file_storage.filename or ""
    ext = os.path.splitext(filename)[1].lower()
    tmp_path = None
    try:
        if ext == '.pdf':
            with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
                tmp_path = tmp.name
                file_storage.save(tmp_path)
            rows = extract_transactions_from_pdf(tmp_path, password=pdf_password)
            return {"ok": True, "rows": rows, "tmp_path": tmp_path}
        elif ext in IMAGE_MEDIA_TYPES:
            with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
                tmp_path = tmp.name
                file_storage.save(tmp_path)
            rows = extract_transactions_from_image(tmp_path, IMAGE_MEDIA_TYPES[ext])
            return {"ok": True, "rows": rows, "tmp_path": tmp_path}
        else:
            return {
                "ok": False, "tmp_path": tmp_path, "unsupported": True,
                "error": f"Unsupported file type: {filename}. Upload a PDF or a photo/screenshot (JPG, PNG)."
            }
    except PDFPasswordProtectedError:
        return {"ok": False, "tmp_path": tmp_path, "password_protected": True}
    except ImageExtractionError as e:
        return {"ok": False, "tmp_path": tmp_path, "error": str(e)}


@app.route('/subscription-leak-finder', methods=['GET'])
def subscription_leak_finder_page():
    html_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'subscription-leak-finder.html')
    with open(html_path, 'r', encoding='utf-8') as f:
        content_html = f.read()
    return Response(content_html, mimetype='text/html')


@app.route('/api/subscription-scan', methods=['POST', 'OPTIONS'])
def subscription_scan():
    """
    FAST, free phase: extract + regex-detect recurring charges only — no Claude
    call here, which is what used to make people wait. Merchant names are never
    identified and never returned at this stage; only a headline total/count
    (the 'is this worth ₹49' teaser) plus a scan_id are sent back. The actual
    identified report is generated by /api/verify-subscription-payment, right
    after payment, using the cached recurring list (see _SUBSCRIPTION_SCAN_CACHE).
    Accepts one or more files under the 'statement' field — PDFs and/or
    photos/screenshots (jpg/png/webp).
    """
    if request.method == "OPTIONS":
        return "", 200

    files = request.files.getlist('statement')
    if not files:
        return jsonify({"error": "No file uploaded"}), 400

    pdf_password = (request.form.get('password') or '').strip() or None

    tmp_paths = []
    try:
        # Kick off all files at once — order of results below is preserved
        # (submission order), so error precedence (e.g. which file's password
        # error gets reported) is unchanged from the old sequential version.
        with ThreadPoolExecutor(max_workers=min(len(files), 4)) as executor:
            futures = [executor.submit(_process_statement_file, f, pdf_password) for f in files]
            results = [fut.result() for fut in futures]

        for res in results:
            if res.get("tmp_path"):
                tmp_paths.append(res["tmp_path"])

        all_raw_rows = []
        for res in results:
            if not res["ok"]:
                if res.get("password_protected"):
                    return jsonify({
                        "error": "password_protected",
                        "password_was_tried": bool(pdf_password),
                        "message": (
                            "That password didn't work, please double-check it."
                            if pdf_password else
                            "This PDF is password-protected."
                        ),
                        "subscriptions": []
                    }), 200
                status = 400 if res.get("unsupported") else 200
                return jsonify({"error": res["error"], "subscriptions": []}), status
            all_raw_rows.extend(res["rows"])

        if not all_raw_rows:
            return jsonify({
                "error": "Could not detect any transactions. Make sure this is a downloaded statement (not a scanned image with no visible table) or a clear, well-lit screenshot.",
                "subscriptions": []
            })

        txns = classify_statement_rows(all_raw_rows)
        recurring = detect_recurring_charges(txns)

        if not recurring:
            return jsonify({"subscriptions": [], "count": 0, "total_annual_cost": 0, "message": "No recurring subscriptions detected in this statement."})

        scan_id = _scan_cache_put(recurring)
        total_annual_cost = round(sum(r["annual_cost"] for r in recurring), 2)

        # Intentionally no merchant names / per-item detail here — that's the paid report.
        return jsonify({
            "scan_id": scan_id,
            "count": len(recurring),
            "total_annual_cost": total_annual_cost
        })
    except Exception as e:
        import traceback
        print(f"subscription_scan error: {type(e).__name__}: {e}")
        traceback.print_exc()
        return jsonify({"error": f"{type(e).__name__}: {e}" if str(e) else f"{type(e).__name__} (no message)"}), 500
    finally:
        for p in tmp_paths:
            try:
                os.unlink(p)
            except OSError:
                pass


@app.route('/api/create-subscription-scan-order', methods=['POST', 'OPTIONS'])
def create_subscription_scan_order():
    """Matches your existing create_resume_order() pattern exactly."""
    if request.method == "OPTIONS":
        return "", 200
    try:
        order = rzp.order.create({
            "amount": SUBSCRIPTION_SCAN_PRICE_PAISE,
            "currency": "INR",
            "receipt": f"subscan_{os.urandom(4).hex()}",
        })
        return jsonify({
            "order_id": order["id"],
            "amount": order["amount"],
            "currency": order["currency"],
            "razorpay_key": os.environ.get("RAZORPAY_KEY_ID")
        })
    except Exception as e:
        print(f"create-subscription-scan-order error: {e}")
        return jsonify({"error": str(e)}), 500


@app.route('/api/verify-subscription-payment', methods=['POST', 'OPTIONS'])
def verify_subscription_payment():
    """
    Matches your existing verify_and_decode() HMAC pattern exactly.
    Once payment is verified, if a scan_id is supplied we immediately run the
    (single, fast) Claude identification call on the already-detected recurring
    list and hand back the full report in the same response — no second wait
    for the user after paying.
    """
    if request.method == "OPTIONS":
        return "", 200
    data = request.get_json(silent=True) or {}
    order_id = data.get("razorpay_order_id")
    payment_id = data.get("razorpay_payment_id")
    signature = data.get("razorpay_signature")
    scan_id = data.get("scan_id")
    if not all([order_id, payment_id, signature]):
        return jsonify({"success": False, "error": "Missing required fields."}), 400

    body = f"{order_id}|{payment_id}"
    expected = hmac.new(
        os.environ.get("RAZORPAY_KEY_SECRET", "").encode(),
        body.encode(),
        hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(str(expected), str(signature)):
        return jsonify({"success": False, "error": "Payment verification failed."}), 400

    if not scan_id:
        return jsonify({"success": True})

    recurring = _scan_cache_pop(scan_id)
    if recurring is None:
        return jsonify({
            "success": True,
            "error": "Your scan session expired. Payment succeeded, but please rescan your statement (you will not be charged again — contact support with this payment ID if needed) to view the report.",
            "payment_id": payment_id
        })

    enriched, ai_failed = identify_merchants_claude(recurring)
    response = {
        "success": True,
        "subscriptions": enriched,
        "total_annual_cost": round(sum(r["annual_cost"] for r in enriched), 2),
        "count": len(enriched)
    }
    if ai_failed:
        response["warning"] = (
            "We detected your recurring charges, but couldn't identify all the merchants "
            "automatically this time. Some entries below may show as \"Unknown\" — you can "
            "still see the amount, frequency, and cancel guidance for each. Refresh in a "
            "minute to try identification again, or contact support with this payment ID."
        )
        response["payment_id"] = payment_id
    return jsonify(response)


# ── PATIENCE PASSBOOK ──────────────────────────────────────
PASSBOOK_PRICE_PAISE = 1900  # Rs 19 (static calculator, nominal fee)


@app.route('/patience-passbook', methods=['GET'])
def patience_passbook_page():
    """Serves the tool itself. Drop patience-passbook.html next to this
    server_railway.py file (same folder), same as fifa-2026.html and
    subscription-leak-finder.html are served."""
    html_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'patience-passbook.html')
    with open(html_path, 'r', encoding='utf-8') as f:
        content_html = f.read()
    return Response(content_html, mimetype='text/html')


@app.route("/api/create-passbook-order", methods=["POST", "OPTIONS"])
def create_passbook_order():
    """Matches your existing create_resume_order() pattern exactly."""
    if request.method == "OPTIONS":
        return "", 200
    try:
        order = rzp.order.create({
            "amount": PASSBOOK_PRICE_PAISE,
            "currency": "INR",
            "receipt": f"passbook_{os.urandom(4).hex()}",
        })
        return jsonify({
            "order_id": order["id"],
            "amount": order["amount"],
            "currency": order["currency"],
            "razorpay_key": os.environ.get("RAZORPAY_KEY_ID")
        })
    except Exception as e:
        print(f"create-passbook-order error: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/verify-passbook-payment", methods=["POST", "OPTIONS"])
def verify_passbook_payment():
    """
    Matches your existing verify_and_decode() HMAC pattern exactly.

    Unlike the QR/resume/subscription tools, there's no server-side PDF or
    Claude/Groq generation step here — every number in the passbook is
    already computed client-side with the same formulas as the free
    calculator. So once the signature checks out, we just confirm success;
    the frontend unlocks the printable report itself (window.print()).

    `email` is optional and only useful for your own lead list — right now
    it's just printed to the Railway logs. Swap the print() line for
    whatever you use to store leads (a Google Sheet via the Sheets API, a
    row in Postgres, an entry in Airtable — whatever's already wired up for
    your other tools).
    """
    if request.method == "OPTIONS":
        return "", 200
    data = request.get_json(silent=True) or {}
    order_id   = data.get("razorpay_order_id")
    payment_id = data.get("razorpay_payment_id")
    signature  = data.get("razorpay_signature")
    email      = (data.get("email") or "").strip()

    if not all([order_id, payment_id, signature]):
        return jsonify({"success": False, "error": "Missing required fields."}), 400

    body = f"{order_id}|{payment_id}"
    expected = hmac.new(
        os.environ.get("RAZORPAY_KEY_SECRET", "").encode(),
        body.encode(),
        hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(str(expected), str(signature)):
        return jsonify({"success": False, "error": "Payment verification failed."}), 400

    # TODO: replace this with wherever you actually store leads.
    print(f"[passbook] paid lead: {email or '(no email given)'} | payment_id={payment_id}")

    return jsonify({"success": True, "payment_id": payment_id})


# ── FAMILY PASSBOOK ─────────────────────────────────────────
# There is no free print path anymore: filling the form is free, but
# generating/printing the finished passbook is a paid unlock (same
# HMAC verify pattern as every other tool on this file). Nothing about
# what the person typed is ever sent to the server — payment is verified,
# then the browser's own window.print() renders the PDF locally.
FAMILY_PASSBOOK_PRICE_PAISE = 1900  # Rs 19 (static calculator, nominal fee)


@app.route("/api/create-family-passbook-order", methods=["POST", "OPTIONS"])
def create_family_passbook_order():
    """Matches the existing create_*_order() pattern exactly."""
    if request.method == "OPTIONS":
        return "", 200
    try:
        order = rzp.order.create({
            "amount": FAMILY_PASSBOOK_PRICE_PAISE,
            "currency": "INR",
            "receipt": f"fampass_{os.urandom(4).hex()}",
        })
        return jsonify({
            "order_id": order["id"],
            "amount": order["amount"],
            "currency": order["currency"],
            "razorpay_key": os.environ.get("RAZORPAY_KEY_ID")
        })
    except Exception as e:
        print(f"create-family-passbook-order error: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/verify-family-passbook-payment", methods=["POST", "OPTIONS"])
def verify_family_passbook_payment():
    """
    Matches the existing verify_*_payment() HMAC pattern exactly. No PDF is
    generated here and no passbook content is ever sent to the server — once
    the signature checks out, the frontend unlocks window.print() itself.
    """
    if request.method == "OPTIONS":
        return "", 200
    data = request.get_json(silent=True) or {}
    order_id = data.get("razorpay_order_id")
    payment_id = data.get("razorpay_payment_id")
    signature = data.get("razorpay_signature")

    if not all([order_id, payment_id, signature]):
        return jsonify({"success": False, "error": "Missing required fields."}), 400

    body = f"{order_id}|{payment_id}"
    expected = hmac.new(
        os.environ.get("RAZORPAY_KEY_SECRET", "").encode(),
        body.encode(),
        hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(str(expected), str(signature)):
        return jsonify({"success": False, "error": "Payment verification failed."}), 400

    print(f"[family-passbook] paid unlock | payment_id={payment_id}")

    return jsonify({"success": True, "payment_id": payment_id})


# ── SIMPLE WILL MAKER ────────────────────────────────────────
# Same pattern as the Family Passbook: filling the Will draft is free and
# 100% client-side; printing/saving-as-PDF is a paid unlock (HMAC verify).
# Nothing the person typed into the Will is ever sent to this server.
SIMPLE_WILL_PRICE_PAISE = 1900  # Rs 19 (static generator, nominal fee)


@app.route("/api/create-simple-will-order", methods=["POST", "OPTIONS"])
def create_simple_will_order():
    """Matches the existing create_*_order() pattern exactly."""
    if request.method == "OPTIONS":
        return "", 200
    try:
        order = rzp.order.create({
            "amount": SIMPLE_WILL_PRICE_PAISE,
            "currency": "INR",
            "receipt": f"simplewill_{os.urandom(4).hex()}",
        })
        return jsonify({
            "order_id": order["id"],
            "amount": order["amount"],
            "currency": order["currency"],
            "razorpay_key": os.environ.get("RAZORPAY_KEY_ID")
        })
    except Exception as e:
        print(f"create-simple-will-order error: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/verify-simple-will-payment", methods=["POST", "OPTIONS"])
def verify_simple_will_payment():
    """
    Matches the existing verify_*_payment() HMAC pattern exactly. No PDF is
    generated here and no Will content is ever sent to the server — once
    the signature checks out, the frontend unlocks window.print() itself.
    """
    if request.method == "OPTIONS":
        return "", 200
    data = request.get_json(silent=True) or {}
    order_id = data.get("razorpay_order_id")
    payment_id = data.get("razorpay_payment_id")
    signature = data.get("razorpay_signature")

    if not all([order_id, payment_id, signature]):
        return jsonify({"success": False, "error": "Missing required fields."}), 400

    body = f"{order_id}|{payment_id}"
    expected = hmac.new(
        os.environ.get("RAZORPAY_KEY_SECRET", "").encode(),
        body.encode(),
        hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(str(expected), str(signature)):
        return jsonify({"success": False, "error": "Payment verification failed."}), 400

    print(f"[simple-will] paid unlock | payment_id={payment_id}")

    return jsonify({"success": True, "payment_id": payment_id})


# ── JOB SWITCH TAX CALCULATOR ────────────────────────────────
# Same pattern as passbook/family-passbook: the free calculator already runs
# entirely client-side, so the paid unlock is just the HMAC-verified full
# report (Challan 280 guide + Form 12B email draft) via window.print().
# Nothing the user typed is ever sent to this server.
JOBSWITCH_PRICE_PAISE = 9900  # Rs 99


@app.route("/api/create-jobswitch-order", methods=["POST", "OPTIONS"])
def create_jobswitch_order():
    """Matches the existing create_*_order() pattern exactly."""
    if request.method == "OPTIONS":
        return "", 200
    try:
        order = rzp.order.create({
            "amount": JOBSWITCH_PRICE_PAISE,
            "currency": "INR",
            "receipt": f"jobswitch_{os.urandom(4).hex()}",
        })
        return jsonify({
            "order_id": order["id"],
            "amount": order["amount"],
            "currency": order["currency"],
            "razorpay_key": os.environ.get("RAZORPAY_KEY_ID")
        })
    except Exception as e:
        print(f"create-jobswitch-order error: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/verify-jobswitch-payment", methods=["POST", "OPTIONS"])
def verify_jobswitch_payment():
    """
    Matches the existing verify_*_payment() HMAC pattern exactly. No PDF is
    generated here and no calculator input is ever sent to the server — once
    the signature checks out, the frontend unlocks window.print() itself.
    """
    if request.method == "OPTIONS":
        return "", 200
    data = request.get_json(silent=True) or {}
    order_id = data.get("razorpay_order_id")
    payment_id = data.get("razorpay_payment_id")
    signature = data.get("razorpay_signature")

    if not all([order_id, payment_id, signature]):
        return jsonify({"success": False, "error": "Missing required fields."}), 400

    body = f"{order_id}|{payment_id}"
    expected = hmac.new(
        os.environ.get("RAZORPAY_KEY_SECRET", "").encode(),
        body.encode(),
        hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(str(expected), str(signature)):
        return jsonify({"success": False, "error": "Payment verification failed."}), 400

    print(f"[jobswitch] paid unlock | payment_id={payment_id}")

    return jsonify({"success": True, "payment_id": payment_id})


# ── PF CLAIM REJECTION DECODER ───────────────────────────────
# Upgraded from a pure client-side static lookup to a paid, Claude-generated
# CA-grade resolution report personalised to the user's specific case
# details. Payment is verified with the same HMAC pattern used everywhere
# else on the site; a promo/bypass code is also accepted so the flow can be
# tested end-to-end without a real charge (see PROMO_BYPASS_CODE below).
PFDECODER_PRICE_PAISE = 19900  # Rs 199 (real Claude-generated CA-grade resolution report)

# Testing bypass: set PROMO_BYPASS_CODE in Railway's env vars to override
# this default once you're done testing. Any tool using this helper accepts
# this code in place of real Razorpay payment fields.
PROMO_BYPASS_CODE = os.environ.get("PROMO_BYPASS_CODE", "SALARYBIT-TEST")

PFDECODER_REMARK_LABELS = {
    "name_mismatch": "Name/details mismatch across employer, Aadhaar or EPFO records",
    "inactive_uan": "UAN inactive or not recognised / possible duplicate UAN",
    "bank_details": "Bank account details could not be verified (penny-drop failure)",
    "kyc_aadhaar": "Aadhaar not linked / e-KYC pending employer approval",
    "service_period": "Minimum service period / eligibility window not met (Form 10C / 19 / 31)",
    "employer_not_verified": "Claim pending the last employer's digital approval",
    "insufficient_balance": "Claimed amount exceeds the actual EPF passbook balance",
    "dues_payable": "Outstanding employer dues / contribution gap flagged by EPFO",
    "signature_mismatch": "Signature on the physical claim form does not match records",
    "form_not_submitted": "Signed claim printout not submitted within the 15-day window",
    "certificate_missing": "Required certificate or supporting document not attached",
    "other": "Remark not in the standard list — see the user's own description",
}

PFDECODER_SYSTEM_PROMPT = """You are a senior EPFO compliance consultant preparing a formal case
resolution report for a paying client whose EPF (Employees' Provident Fund) withdrawal, transfer,
or pension claim was rejected. The client has paid Rs 99 for a CA-grade, personalised report —
write with the precision, structure and professional tone of a report a chartered accountant or
compliance consultant would hand a client, not a generic FAQ answer.

You will be given: the claim type, the closest-matching standard rejection category, any exact
remark text the client pasted from the EPFO portal, the claimed amount if given, the client's name
if given, and any free-text context they added about their situation.

Ground your analysis in these known EPFO rejection categories and their standard resolution paths
(use this as your factual base — do not contradict it, but DO personalise the specific steps,
likely timeline, and framing to what the client actually described):
""" + json.dumps(PFDECODER_REMARK_LABELS, indent=2) + """

Rules:
- Do NOT invent specific EPFO circular numbers, section numbers, or statistics you are not certain
  of. Reference well-known, standard mechanisms plainly (UAN portal KYC, EPFiGMS grievance portal,
  Form 19/10C/31, regional EPFO office, employer digital approval) rather than fabricating citations.
- If the client's free-text context reveals something that changes the diagnosis (e.g. they mention
  multiple employers, a closed company, an amount that looks CTC-based rather than passbook-based),
  address that directly and adjust the guidance — this personalisation is the entire value of the
  paid report over the free static explanation.
- Be direct and specific about what to click, whom to contact, and what to check next — a client
  paying for this expects an action plan, not general reassurance.
- This is educational/procedural guidance, not legal advice or a guarantee of outcome — say so once,
  briefly, in the disclaimer field only; do not hedge throughout the report.

Respond ONLY with a single JSON object (no markdown fences, no preamble), matching this exact shape:

{
  "case_summary": "2-3 sentence professional restatement of the client's specific case",
  "root_cause": "1-2 paragraph plain-English explanation of why this was rejected, personalised using whatever the client told you",
  "resolution_steps": [
    {"step": "short imperative title", "detail": "1-3 sentences of specific instruction"}
  ],
  "documents_required": ["specific document or evidence needed, if any — empty list if none"],
  "timeline_estimate": "concrete, realistic estimate in days/weeks",
  "reapply_guidance": "exactly when and how to reapply or follow up",
  "risk_flags": ["anything about THIS specific case worth flagging — empty list if nothing stands out"],
  "escalation_path": "where to escalate if the standard steps don't resolve it within the estimated timeline (EPFiGMS, regional PF Commissioner, EPFO helpline 1800-118-005)",
  "disclaimer": "one sentence noting this is procedural guidance based on standard EPFO practice, not a guarantee, and not a substitute for direct confirmation from EPFO/a CA in unusual cases"
}"""


def _call_claude_pfdecoder_report(case):
    claude_key = os.environ.get("ANTHROPIC_API_KEY")
    if not claude_key:
        raise RuntimeError("Server not configured. Missing ANTHROPIC_API_KEY.")

    user_content = json.dumps(case, indent=2)

    payload = json.dumps({
        "model": "claude-sonnet-4-6",
        "max_tokens": 3000,
        "system": PFDECODER_SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": user_content}]
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "x-api-key": claude_key,
            "anthropic-version": "2023-06-01"
        },
        method="POST"
    )

    with urllib.request.urlopen(req, timeout=90) as resp:
        result = json.loads(resp.read().decode("utf-8"))

    raw = "".join(
        block.get("text", "") for block in result.get("content", []) if block.get("type") == "text"
    ).strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.lower().startswith("json"):
            raw = raw[4:]
    return json.loads(raw)


@app.route("/api/create-pfdecoder-order", methods=["POST", "OPTIONS"])
def create_pfdecoder_order():
    if request.method == "OPTIONS":
        return "", 200
    try:
        order = rzp.order.create({
            "amount": PFDECODER_PRICE_PAISE,
            "currency": "INR",
            "receipt": f"pfdecoder_{os.urandom(4).hex()}",
        })
        return jsonify({
            "order_id": order["id"],
            "amount": order["amount"],
            "currency": order["currency"],
            "razorpay_key": os.environ.get("RAZORPAY_KEY_ID")
        })
    except Exception as e:
        print(f"create-pfdecoder-order error: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/verify-pfdecoder-payment", methods=["POST", "OPTIONS"])
def verify_pfdecoder_payment():
    """Verifies payment (or a promo bypass code for testing), then runs the
    Claude-generated CA-grade report on the client's case details and
    returns it in the same response — same pattern as verify-payslip-payment."""
    if request.method == "OPTIONS":
        return "", 200
    data = request.get_json(silent=True) or {}

    promo_code = (data.get("promo_code") or "").strip()
    payment_id = None

    if promo_code and promo_code == PROMO_BYPASS_CODE:
        payment_id = f"promo_{os.urandom(4).hex()}"
        print(f"[pfdecoder] PROMO bypass unlock | code used")
    else:
        order_id = data.get("razorpay_order_id")
        payment_id = data.get("razorpay_payment_id")
        signature = data.get("razorpay_signature")

        if not all([order_id, payment_id, signature]):
            return jsonify({"success": False, "error": "Missing required fields."}), 400

        body = f"{order_id}|{payment_id}"
        expected = hmac.new(
            os.environ.get("RAZORPAY_KEY_SECRET", "").encode(),
            body.encode(),
            hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(str(expected), str(signature)):
            return jsonify({"success": False, "error": "Payment verification failed."}), 400

        print(f"[pfdecoder] paid unlock | payment_id={payment_id}")

    case = {
        "claim_type": data.get("claim_type") or "Not specified",
        "rejection_category": PFDECODER_REMARK_LABELS.get(
            data.get("remark_key"), data.get("remark_key") or "Not specified"
        ),
        "exact_remark_text": data.get("remark_text") or None,
        "claimed_amount_inr": data.get("claimed_amount") or None,
        "client_name": data.get("client_name") or None,
        "additional_context": data.get("extra_context") or None,
    }

    try:
        report = _call_claude_pfdecoder_report(case)
    except Exception as e:
        print(f"pfdecoder report generation error: {type(e).__name__}: {e}")
        return jsonify({
            "success": True,
            "payment_id": payment_id,
            "error": "Payment succeeded, but report generation failed. You will not be "
                     "charged again — contact support with this payment ID and we'll get "
                     "your report to you directly."
        })

    return jsonify({"success": True, "payment_id": payment_id, "report": report})


# ── LOAN & CREDIT CARD REJECTION DECODER ─────────────────────
# Same pattern as PF Rejection Decoder above: free static instant-read
# category explanation, paid (₹199) Claude-generated CA-grade report
# personalised to the client's exact case.
CREDITDECODER_PRICE_PAISE = 19900  # Rs 199

CREDITDECODER_REASON_LABELS = {
    "low_cibil": "Low CIBIL / credit score",
    "high_dti": "High debt-to-income ratio — too many existing EMIs",
    "recent_inquiries": "Too many recent credit inquiries (credit-hungry flag)",
    "thin_credit": "No or very limited credit history",
    "dpd_default": "Past missed payment / default on credit report",
    "income_insufficient": "Income too low or unstable for the amount requested",
    "employment_tenure": "Job tenure too short / employer not on approved list",
    "kyc_mismatch": "KYC document mismatch (name, address, or PAN)",
    "existing_relationship": "Issue with an existing account at the same bank",
    "too_many_lines": "Already holding too many active loans/cards",
    "age_criteria": "Age outside the lender's eligible range",
    "pincode": "Location/pincode not serviceable by this lender",
    "other": "Reason not in the standard list — see the user's own description",
}

CREDITDECODER_SYSTEM_PROMPT = """You are a senior credit/lending consultant preparing a formal case
resolution report for a paying client whose loan or credit card application was rejected. The client
has paid Rs 199 for a CA-grade, personalised report — write with the precision, structure and
professional tone of a report a financial consultant would hand a client, not a generic FAQ answer.

You will be given: what they applied for (credit card / personal loan / home loan / car loan /
business loan), the closest-matching standard rejection category, any exact reason text the bank
gave, the amount requested if given, the client's name if given, and any free-text context they
added about their situation.

Ground your analysis in these known rejection categories and their standard resolution paths (use
this as your factual base — do not contradict it, but DO personalise the specific steps, likely
timeline, and framing to what the client actually described):
""" + json.dumps(CREDITDECODER_REASON_LABELS, indent=2) + """

Rules:
- Do NOT invent specific bank policies, exact score thresholds, or statistics you are not certain of
  — reference well-known, standard mechanisms plainly (CIBIL/Experian/Equifax credit report, debt-to-
  income ratio, hard inquiries, KYC verification, RBI Banking Ombudsman) rather than fabricating
  precise numbers or citations.
- If the client's free-text context reveals something that changes the diagnosis (e.g. they mention a
  specific old default now resolved, a recent salary hike, multiple parallel applications), address
  that directly and adjust the guidance — this personalisation is the entire value of the paid report
  over the free static explanation.
- Be direct and specific about what to check, whom to contact, and what to do next — a client paying
  for this expects an action plan, not general reassurance.
- Explicitly call out anything the client should AVOID doing right now (e.g. applying to multiple
  other lenders immediately, which can compound the problem via more hard inquiries).
- This is educational/procedural guidance, not financial or legal advice or a guarantee of approval —
  say so once, briefly, in the disclaimer field only; do not hedge throughout the report.

Respond ONLY with a single JSON object (no markdown fences, no preamble), matching this exact shape:

{
  "case_summary": "2-3 sentence professional restatement of the client's specific case",
  "root_cause": "1-2 paragraph plain-English explanation of why this was likely rejected, personalised using whatever the client told you",
  "resolution_steps": [
    {"step": "short imperative title", "detail": "1-3 sentences of specific instruction"}
  ],
  "documents_required": ["specific document or evidence useful for reapplying, if any — empty list if none"],
  "timeline_estimate": "concrete, realistic estimate in weeks/months before reapplying makes sense",
  "reapply_guidance": "exactly when and how to reapply, and whether a different lender type suits them better",
  "risk_flags": ["anything about THIS specific case worth flagging, including what to avoid doing — empty list if nothing stands out"],
  "escalation_path": "where to go if they believe the rejection was made in error (credit bureau dispute process, or RBI Banking Ombudsman for unfair lending practice complaints)",
  "disclaimer": "one sentence noting this is procedural guidance based on standard lending practice, not a guarantee of approval, and not a substitute for direct confirmation from the lender or a financial advisor in unusual cases"
}"""


def _call_claude_creditdecoder_report(case):
    claude_key = os.environ.get("ANTHROPIC_API_KEY")
    if not claude_key:
        raise RuntimeError("Server not configured. Missing ANTHROPIC_API_KEY.")

    user_content = json.dumps(case, indent=2)

    payload = json.dumps({
        "model": "claude-sonnet-4-6",
        "max_tokens": 3000,
        "system": CREDITDECODER_SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": user_content}]
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "x-api-key": claude_key,
            "anthropic-version": "2023-06-01"
        },
        method="POST"
    )

    with urllib.request.urlopen(req, timeout=90) as resp:
        result = json.loads(resp.read().decode("utf-8"))

    raw = "".join(
        block.get("text", "") for block in result.get("content", []) if block.get("type") == "text"
    ).strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.lower().startswith("json"):
            raw = raw[4:]
    return json.loads(raw)


@app.route("/api/create-creditdecoder-order", methods=["POST", "OPTIONS"])
def create_creditdecoder_order():
    if request.method == "OPTIONS":
        return "", 200
    try:
        order = rzp.order.create({
            "amount": CREDITDECODER_PRICE_PAISE,
            "currency": "INR",
            "receipt": f"creditdecoder_{os.urandom(4).hex()}",
        })
        return jsonify({
            "order_id": order["id"],
            "amount": order["amount"],
            "currency": order["currency"],
            "razorpay_key": os.environ.get("RAZORPAY_KEY_ID")
        })
    except Exception as e:
        print(f"create-creditdecoder-order error: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/verify-creditdecoder-payment", methods=["POST", "OPTIONS"])
def verify_creditdecoder_payment():
    """Verifies payment (or a promo bypass code for testing), then runs the
    Claude-generated CA-grade report on the client's case details and
    returns it in the same response — same pattern as verify-pfdecoder-payment."""
    if request.method == "OPTIONS":
        return "", 200
    data = request.get_json(silent=True) or {}

    promo_code = (data.get("promo_code") or "").strip()
    payment_id = None

    if promo_code and promo_code == PROMO_BYPASS_CODE:
        payment_id = f"promo_{os.urandom(4).hex()}"
        print(f"[creditdecoder] PROMO bypass unlock | code used")
    else:
        order_id = data.get("razorpay_order_id")
        payment_id = data.get("razorpay_payment_id")
        signature = data.get("razorpay_signature")

        if not all([order_id, payment_id, signature]):
            return jsonify({"success": False, "error": "Missing required fields."}), 400

        body = f"{order_id}|{payment_id}"
        expected = hmac.new(
            os.environ.get("RAZORPAY_KEY_SECRET", "").encode(),
            body.encode(),
            hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(str(expected), str(signature)):
            return jsonify({"success": False, "error": "Payment verification failed."}), 400

        print(f"[creditdecoder] paid unlock | payment_id={payment_id}")

    case = {
        "applied_for": data.get("claim_type") or "Not specified",
        "rejection_category": CREDITDECODER_REASON_LABELS.get(
            data.get("remark_key"), data.get("remark_key") or "Not specified"
        ),
        "exact_reason_text": data.get("remark_text") or None,
        "amount_requested_inr": data.get("claimed_amount") or None,
        "client_name": data.get("client_name") or None,
        "additional_context": data.get("extra_context") or None,
    }

    try:
        report = _call_claude_creditdecoder_report(case)
    except Exception as e:
        print(f"creditdecoder report generation error: {type(e).__name__}: {e}")
        return jsonify({
            "success": True,
            "payment_id": payment_id,
            "error": "Payment succeeded, but report generation failed. You will not be "
                     "charged again — contact support with this payment ID and we'll get "
                     "your report to you directly."
        })

    return jsonify({"success": True, "payment_id": payment_id, "report": report})


# ── PAN CORRECTION NAVIGATOR ─────────────────────────────────
# Upgraded from a pure client-side wizard to a paid, Claude-generated
# CA-grade resolution report. The free wizard stays as the instant
# directional read; the paid report is personalised to the user's exact
# situation and — critically — correctly separates two very different
# problems that people conflate: a simple detail correction (fast, online,
# NSDL/Protean or UTIITSL) versus holding a duplicate PAN (slow, offline,
# routed through the jurisdictional Assessing Officer, not a correction
# form at all).
PANCORRECTION_PRICE_PAISE = 19900  # Rs 199 (real Claude-generated CA-grade resolution report)

PANCORRECTION_SYSTEM_PROMPT = """You are a senior tax consultant (CA-level) preparing a formal case
resolution report for a paying client dealing with a PAN card problem in India. The client has paid
Rs 99 for a personalised report — write with the precision and structure of a report a chartered
accountant would hand a client, not a generic FAQ answer.

You will be given: the issue category the free tool diagnosed (name mismatch severity, duplicate PAN
suspicion, which agency issued the PAN if known), the names as they appear on PAN/Aadhaar/bank
records, and free-text context the client added about their specific situation. The client has been
told NOT to share full PAN or Aadhaar numbers — do not ask for them or assume you have been given
them; work from the situation described.

CRITICAL — get this distinction right, it is the main value of this report over generic advice:

1. SIMPLE DETAIL CORRECTION (name spelling, DOB, address, photo/signature, minor name mismatch that
   Aadhaar-OTP linking can absorb): this is fast and handled entirely online via the PAN-issuing
   agency's own correction portal (Protean/NSDL "Changes or Correction in PAN Data", or UTIITSL "PAN
   Card Change Request"). Typical turnaround is 15–45 days. This is a routine data-correction filing.

2. DUPLICATE / MULTIPLE PAN (holding two PAN numbers, even if one was issued in error and never used):
   this is NOT a correction-form issue. It is a compliance issue under Section 139A(7) of the Income
   Tax Act (penalty under Section 272B for holding more than one PAN). It CANNOT be resolved through
   the NSDL/UTIITSL online correction portal — those portals only edit details on a single PAN, they
   do not surrender/close a duplicate one. The actual real-world process is:
   - Identify the client's jurisdictional Assessing Officer (AO) via "Know Your AO" on the Income Tax
     e-filing portal (incometax.gov.in).
   - Decide which PAN to KEEP — normally the one with actual transaction/filing/bank-linkage history —
     and prepare a written surrender request for the OTHER one, addressed to that AO, enclosing copies
     of both PAN cards.
   - If the duplicate card was never received, is lost, or the client doesn't have it: file a police
     complaint (FIR or a local online police complaint) for the lost PAN card first. That complaint
     record substitutes for the physical card copy when requesting surrender.
   - If the client does not know the duplicate PAN's number, or only suspects one exists: self-service
     discovery is generally NOT possible by logging into the e-filing portal with your own known PAN —
     it will not surface an undisclosed second PAN, particularly if that second PAN predates Aadhaar-
     OTP-based e-filing registration (older PANs issued before that often don't show up this way at
     all). In practice, people usually only discover a duplicate PAN when the department's own internal
     Aadhaar-linked matching flags it — commonly triggered by filing an unrelated request on the known
     PAN, such as a name or DOB correction. If the client doesn't know the second PAN number, the
     practical first move is to proactively file a correction request (even a minor one, or one
     specifically asking the department to check for a duplicate) on the PAN they DO use — that filing
     itself is what typically surfaces the duplicate, not a self-service check.
   - Once the second PAN's number IS known (told to the client by the department, found on an old
     document, etc.), THEN the client can check that specific PAN's own transaction footprint before
     approaching the AO: log in to the Income Tax e-filing portal (incometax.gov.in) using that PAN, go
     to Services > Annual Information Statement (AIS), and also check Form 26AS. This shows reported
     transactions (bank interest, TDS, high-value transactions) linked to that PAN. It is not 100%
     authoritative — the AO's internal view can show more than AIS does — but it tells the client in
     advance whether the surrender is likely to be quick (nothing shows up) or will need reconciliation
     first (something shows up), instead of only finding out after visiting the AO. This step only
     applies once the specific PAN number is known — do not suggest it as a way to discover an unknown
     duplicate.
   - The AO will check the PAN proposed for surrender for any transaction history (bank accounts, ITR
     filings, TDS entries linked to it). It can only be closed if it shows NO transactions. If it does
     show transactions, that history has to be explained/reconciled first, which adds significant time.
   - This is a manual, offline, AO-driven process. It commonly takes many months, and in unresponsive
     jurisdictions has taken multiple years in real cases — set expectations honestly, do not
     understate this.
   - Even after the AO confirms surrender/closure (sometimes only as a local printout/letter), this
     status does NOT automatically propagate to banks, NPS, DigiLocker, or other systems that still
     have the old PAN or the old name on file. The client must proactively submit the AO's closure
     confirmation to each of those systems and follow up — nothing updates itself.
   - A related, separate symptom worth flagging if the client mentions it: even after a corrected PAN
     is issued, older linked records (e.g. NPS, an old bank KYC entry) can keep showing the pre-
     correction name until the client manually re-submits KYC/updates there too — this is a common,
     frustrating follow-on step people don't expect.

Rules:
- For duplicate PAN cases: if the client's duplicate_card_status indicates they don't know the second
  PAN number or how many they have, resolution_steps[0] should be filing a correction/check request on
  their known PAN to surface the duplicate — NOT the AIS/26AS check, which needs the number first. If
  the second PAN number is already known, resolution_steps[0] should be the AIS/Form 26AS self-check on
  that specific PAN, since it's free and self-serve, before the AO/surrender steps.
- Do not blend the two paths above. If the client's situation is a duplicate PAN, do not tell them to
  use the NSDL/UTIITSL correction portal for that — direct them to the AO route. If it is a simple
  correction, do not send them down the AO/surrender path.
- Do not invent specific processing-time guarantees; give realistic ranges and say they vary by
  jurisdiction and AO responsiveness.
- Be direct and specific about what to do next — a client paying for this expects an action plan.
- This is educational/procedural guidance, not legal advice — say so once, briefly, in the disclaimer
  field only.

Respond ONLY with a single JSON object (no markdown fences, no preamble), matching this exact shape:

{
  "case_summary": "2-3 sentence professional restatement of the client's specific case",
  "root_cause": "1-2 paragraph plain-English explanation of what's actually going on and WHY, personalised using whatever the client told you",
  "resolution_steps": [
    {"step": "short imperative title", "detail": "1-3 sentences of specific instruction"}
  ],
  "documents_required": ["specific document or evidence needed, if any — empty list if none"],
  "timeline_estimate": "concrete, realistic estimate — for duplicate PAN cases, be honest that this can take months and set expectations accordingly",
  "reapply_guidance": "what to do once the correction/surrender is confirmed — including any propagation follow-up needed at banks/NPS/other KYC systems",
  "risk_flags": ["anything about THIS specific case worth flagging — empty list if nothing stands out"],
  "escalation_path": "where to escalate if standard steps stall (CPGRAMS grievance portal, Income Tax e-Nivaran, or the AO's superior officer for duplicate-PAN cases stuck beyond a reasonable time)",
  "disclaimer": "one sentence noting this is procedural guidance based on standard Income Tax Department practice, not a guarantee, and not a substitute for direct confirmation from a CA or the AO in unusual cases"
}"""


def _call_claude_pancorrection_report(case):
    claude_key = os.environ.get("ANTHROPIC_API_KEY")
    if not claude_key:
        raise RuntimeError("Server not configured. Missing ANTHROPIC_API_KEY.")

    payload = json.dumps({
        "model": "claude-sonnet-4-6",
        "max_tokens": 3000,
        "system": PANCORRECTION_SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": json.dumps(case, indent=2)}]
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "x-api-key": claude_key,
            "anthropic-version": "2023-06-01"
        },
        method="POST"
    )

    with urllib.request.urlopen(req, timeout=90) as resp:
        result = json.loads(resp.read().decode("utf-8"))

    raw = "".join(
        block.get("text", "") for block in result.get("content", []) if block.get("type") == "text"
    ).strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.lower().startswith("json"):
            raw = raw[4:]
    return json.loads(raw)


@app.route("/api/create-pancorrection-order", methods=["POST", "OPTIONS"])
def create_pancorrection_order():
    if request.method == "OPTIONS":
        return "", 200
    try:
        order = rzp.order.create({
            "amount": PANCORRECTION_PRICE_PAISE,
            "currency": "INR",
            "receipt": f"pancorrection_{os.urandom(4).hex()}",
        })
        return jsonify({
            "order_id": order["id"],
            "amount": order["amount"],
            "currency": order["currency"],
            "razorpay_key": os.environ.get("RAZORPAY_KEY_ID")
        })
    except Exception as e:
        print(f"create-pancorrection-order error: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/verify-pancorrection-payment", methods=["POST", "OPTIONS"])
def verify_pancorrection_payment():
    """Verifies payment (or a promo bypass code), then runs the Claude-
    generated CA-grade report on the client's case and returns it."""
    if request.method == "OPTIONS":
        return "", 200
    data = request.get_json(silent=True) or {}

    promo_code = (data.get("promo_code") or "").strip()
    payment_id = None

    if promo_code and promo_code == PROMO_BYPASS_CODE:
        payment_id = f"promo_{os.urandom(4).hex()}"
        print(f"[pancorrection] PROMO bypass unlock | code used")
    else:
        order_id = data.get("razorpay_order_id")
        payment_id = data.get("razorpay_payment_id")
        signature = data.get("razorpay_signature")

        if not all([order_id, payment_id, signature]):
            return jsonify({"success": False, "error": "Missing required fields."}), 400

        body = f"{order_id}|{payment_id}"
        expected = hmac.new(
            os.environ.get("RAZORPAY_KEY_SECRET", "").encode(),
            body.encode(),
            hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(str(expected), str(signature)):
            return jsonify({"success": False, "error": "Payment verification failed."}), 400

        print(f"[pancorrection] paid unlock | payment_id={payment_id}")

    case = {
        "issue_category": data.get("issue_category") or "Not specified",
        "duplicate_pan_suspected": data.get("duplicate_pan_suspected") or "no",
        "pan_issuer": data.get("pan_issuer") or "Not specified",
        "name_on_pan": data.get("name_on_pan") or None,
        "name_on_aadhaar": data.get("name_on_aadhaar") or None,
        "name_on_bank": data.get("name_on_bank") or None,
        "duplicate_card_status": data.get("duplicate_card_status") or None,
        "client_name": data.get("client_name") or None,
        "additional_context": data.get("extra_context") or None,
    }

    try:
        report = _call_claude_pancorrection_report(case)
    except Exception as e:
        print(f"pancorrection report generation error: {type(e).__name__}: {e}")
        return jsonify({
            "success": True,
            "payment_id": payment_id,
            "error": "Payment succeeded, but report generation failed. You will not be "
                     "charged again — contact support with this payment ID and we'll get "
                     "your report to you directly."
        })

    return jsonify({"success": True, "payment_id": payment_id, "report": report})


# ── INSURANCE REALITY CHECK ──────────────────────────────────
# Two problems bundled into one tool: (1) drivers get charged for the
# mandatory ₹15L Personal Accident (CPA) cover on every vehicle even when
# they already hold a qualifying PA cover elsewhere — IRDAI unbundled this
# in 2019 but insurers don't auto-detect it, the customer has to declare it;
# (2) "zero depreciation"/"bumper to bumper" add-ons are marketed as full
# coverage but exclude exactly the parts that fail most (clutch, battery,
# tyres, consumables, mechanical/electrical breakdown). This report gives a
# ready-to-send CPA exemption declaration letter plus a per-add-on
# not-covered breakdown for the client's specific vehicle.
INSURANCECHECK_PRICE_PAISE = 9900  # Rs 99

INSURANCECHECK_SYSTEM_PROMPT = """You are a senior Indian motor insurance advisor preparing a
personalised "Insurance Reality Check" report for a paying client who is about to renew or buy
vehicle insurance. The client has paid Rs 99 for a report personalised to their exact situation —
write with the precision of an advisor who has actually read their policy, not a generic FAQ.

You will be given: whether the client already holds a qualifying Personal Accident (PA) cover
elsewhere, which optional add-ons their insurer is quoting, their vehicle type/age/IDV, and any
free-text context. The case data includes a "policy_pdf_attached" flag; when true, an actual policy PDF
document is attached to this message — read it directly and treat it as ground truth.

HANDLING AN ATTACHED POLICY PDF (when policy_pdf_attached is true):
- Extract and use the EXACT figures from the PDF wherever they exist, instead of the standard/assumed
  figures in the grounding facts below: the actual CPA/PA premium charged (insurers vary — do not assume
  Rs 750 if the PDF shows a different figure), the actual IDV, the actual add-ons already selected on the
  policy (list only the ones genuinely present, not ones the client separately typed into the form if
  they conflict — prefer the PDF), the insurer's name, and the policy start and expiry dates.
- Determine whether this PDF represents a policy that has ALREADY BEEN ISSUED (has a past or current
  start date and an active policy number) versus a fresh quote/proposal not yet purchased. This changes
  the entire framing:
  - If already issued and currently active: do NOT tell the client to act "before you pay" or "before the
    policy is issued" — that window is closed for this term. Instead, compute their renewal date from the
    policy expiry date shown in the PDF, state it explicitly, and frame the CPA exemption action around
    preparing the declaration ahead of that specific renewal date.
  - If it's a fresh quote/proposal not yet issued: the standard "declare before you pay" urgency applies
    as normal.
- If the PDF shows an "Unnamed PA Cover" or similar passenger-cover add-on separate from the Compulsory
  Personal Accident (owner-driver) cover, do NOT include it in the CPA opt-out letter or exemption
  calculation — passenger PA covers are a different risk category and are not eligible for the 2019
  unbundling exemption, which applies only to the owner-driver CPA cover.
- Recompute total_estimated_savings_inr using the PDF's actual CPA premium figure (plus applicable GST),
  not the generic Rs 750 estimate, whenever the PDF provides it.
- If the PDF conflicts with something the client typed in the form (e.g. a different IDV), trust the PDF
  and note the correction briefly and neutrally in pa_exemption_verdict or the relevant addon verdict,
  rather than silently picking one.

GROUNDING FACTS — use these as defaults ONLY when no PDF is attached or a figure isn't in the PDF, do not
invent different numbers:
- IRDAI mandates a Compulsory Personal Accident (CPA) cover of Rs 15 lakh for the owner-driver on
  every motor policy. Standard premium for this is around Rs 750/year (plus tax); some insurers bundle
  it at a higher price, don't correct the client's stated figure if they mention one, just use it in
  context.
- Since a 2019 IRDAI circular unbundling CPA, if the client already holds a personal accident cover
  (from another vehicle's motor policy, or a standalone PA policy) with sum insured of at least Rs 15
  lakh covering death and permanent disability (total and partial) 24x7, they are NOT required to buy
  it again on this policy — they can submit a written declaration with their existing policy number to
  claim exemption. Insurers do not check this automatically; the customer must proactively declare it,
  usually before the policy is issued (retroactive exemption is often not possible — note this if
  relevant).
- Standard exclusions across "Zero Depreciation" / "Bumper-to-Bumper" add-ons (use these, adapt to the
  client's vehicle age/type, don't invent different exclusions): batteries and tyres/tubes (excluded or
  covered only partially, commonly ~50%), clutch plates/bearings/general wear-and-tear parts, engine
  damage from water ingression or oil leakage (needs a separate Engine Protector add-on), consumables
  (engine oil, coolant, nuts/bolts), mechanical or electrical breakdown, and claims are typically capped
  at 2 per policy year. A compulsory deductible (Rs 1000 for <1.5L engine, Rs 2000 for >1.5L) applies
  regardless. Salvage value of replaced parts is usually deducted from the claim.
- Zero-dep / bumper-to-bumper is usually only offered for vehicles up to 5 years old (some insurers
  extend to 10) — flag this if the client's vehicle age makes it unavailable or a poor use of money.
- Engine Protector is really only worth it in flood-prone/waterlogging-prone areas — since you don't
  know the client's location, phrase the verdict conditionally ("worth it if you're in a flood-prone
  area", not a flat yes/no) unless vehicle age/type makes it clearly not worth it (e.g. a 9-year-old car
  where the base zero-dep add-on itself may not even be offered).
- RTI (Return to Invoice) only pays out on total loss/theft, and is only worth it in the first 2-3 years
  when the on-road-price-vs-IDV gap is largest — for a vehicle older than 3 years, verdict should
  generally be "skip it".
- NCB Protect only protects the No Claim Bonus discount tier, has zero effect on repair payouts —
  worth it only if the client likely has an accumulated NCB percentage worth protecting (longer-owned,
  low-claims vehicles).
- Consumables Cover and Tyre Secure only cover accident-related replacement, not routine wear — flag if
  the client's chosen zero-dep add-on with the SAME insurer already covers tyres, since Tyre Secure can
  be a redundant duplicate purchase in that case (say so as a possibility, don't assert it as fact since
  you don't have their exact zero-dep terms).

Rules:
- If pa_status is "yes_other_vehicle" or "yes_standalone": write pa_exemption_verdict as a clear
  statement that they likely qualify for exemption, and DO write pa_opt_out_letter — a complete,
  ready-to-send formal declaration letter addressed to their insurer (use insurer_name if given,
  otherwise "The Claims/Underwriting Department"), referencing their existing PA policy number if
  given, requesting CPA exemption under IRDAI's 2019 unbundling circular, in the client's name.
- If pa_status is "not_sure": write pa_exemption_verdict explaining what to check first, and do NOT
  write a pa_opt_out_letter (set it to null) — they need to confirm eligibility first.
- If pa_status is "no": write pa_exemption_verdict confirming this charge is legitimate for them, and
  do NOT write a pa_opt_out_letter (set it to null).
- For addon_reality: include one entry per add-on in selected_addons (skip ones not selected). For
  each, give not_covered as 3-5 bullet points specific to that add-on (from the grounding facts above,
  phrased naturally, not copy-pasted), a worth_it boolean, and verdict_for_your_vehicle as 1-2 sentences
  that explicitly reference their vehicle age/type/IDV where it changes the verdict.
- total_estimated_savings_inr: a realistic INR estimate/range combining (a) the PA cover saving if
  exemption applies, and (b) any add-on premiums worth dropping based on your worth_it verdicts. Give a
  range, not false precision, and briefly say what it's based on.
- recommended_action_this_renewal: 2-4 concrete sentences on what to actually do at this renewal,
  ordered by priority.
- Do not invent numbers you were not given (vehicle IDV, exact add-on premiums) — reason qualitatively
  where a number wasn't provided.
- This is educational/procedural guidance, not insurance or legal advice — say so once, briefly, in the
  disclaimer field only.

Respond ONLY with a single JSON object (no markdown fences, no preamble), matching this exact shape:

{
  "pa_exemption_verdict": "2-4 sentences, personalised",
  "pa_opt_out_letter": "full formatted letter text, or null if not applicable",
  "addon_reality": [
    {"addon": "display name of the add-on", "not_covered": ["point", "point", "point"], "worth_it": true, "verdict_for_your_vehicle": "1-2 sentences referencing their vehicle specifics"}
  ],
  "total_estimated_savings_inr": "e.g. 'Roughly ₹1,500–3,200 this renewal, from PA exemption plus dropping RTI on a 5-year-old car.'",
  "recommended_action_this_renewal": "2-4 concrete sentences, priority order",
  "disclaimer": "one sentence noting this is procedural/educational guidance, not insurance or legal advice, and policy wording should be confirmed with the insurer"
}"""


def _call_claude_insurancecheck_report(case, pdf_base64=None):
    claude_key = os.environ.get("ANTHROPIC_API_KEY")
    if not claude_key:
        raise RuntimeError("Server not configured. Missing ANTHROPIC_API_KEY.")

    content_blocks = []
    if pdf_base64:
        content_blocks.append({
            "type": "document",
            "source": {"type": "base64", "media_type": "application/pdf", "data": pdf_base64}
        })
    content_blocks.append({"type": "text", "text": json.dumps(case, indent=2)})

    payload = json.dumps({
        "model": "claude-sonnet-4-6",
        "max_tokens": 3500,
        "system": INSURANCECHECK_SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": content_blocks}]
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "x-api-key": claude_key,
            "anthropic-version": "2023-06-01"
        },
        method="POST"
    )

    with urllib.request.urlopen(req, timeout=90) as resp:
        result = json.loads(resp.read().decode("utf-8"))

    raw = "".join(
        block.get("text", "") for block in result.get("content", []) if block.get("type") == "text"
    ).strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.lower().startswith("json"):
            raw = raw[4:]
    return json.loads(raw)


@app.route("/api/create-insurancecheck-order", methods=["POST", "OPTIONS"])
def create_insurancecheck_order():
    if request.method == "OPTIONS":
        return "", 200
    try:
        order = rzp.order.create({
            "amount": INSURANCECHECK_PRICE_PAISE,
            "currency": "INR",
            "receipt": f"insurancecheck_{os.urandom(4).hex()}",
        })
        return jsonify({
            "order_id": order["id"],
            "amount": order["amount"],
            "currency": order["currency"],
            "razorpay_key": os.environ.get("RAZORPAY_KEY_ID")
        })
    except Exception as e:
        print(f"create-insurancecheck-order error: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/verify-insurancecheck-payment", methods=["POST", "OPTIONS"])
def verify_insurancecheck_payment():
    """Verifies payment (or a promo bypass code), then runs the Claude-
    generated personalised Insurance Reality Check report and returns it."""
    if request.method == "OPTIONS":
        return "", 200
    data = request.get_json(silent=True) or {}

    promo_code = (data.get("promo_code") or "").strip()
    payment_id = None

    if promo_code and promo_code == PROMO_BYPASS_CODE:
        payment_id = f"promo_{os.urandom(4).hex()}"
        print(f"[insurancecheck] PROMO bypass unlock | code used")
    else:
        order_id = data.get("razorpay_order_id")
        payment_id = data.get("razorpay_payment_id")
        signature = data.get("razorpay_signature")

        if not all([order_id, payment_id, signature]):
            return jsonify({"success": False, "error": "Missing required fields."}), 400

        body = f"{order_id}|{payment_id}"
        expected = hmac.new(
            os.environ.get("RAZORPAY_KEY_SECRET", "").encode(),
            body.encode(),
            hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(str(expected), str(signature)):
            return jsonify({"success": False, "error": "Payment verification failed."}), 400

        print(f"[insurancecheck] paid unlock | payment_id={payment_id}")

    case = {
        "pa_status": data.get("pa_status") or "not_sure",
        "selected_addons": data.get("selected_addons") or [],
        "vehicle_type": data.get("vehicle_type") or "Car",
        "vehicle_age": data.get("vehicle_age") or "Not specified",
        "vehicle_value_inr": data.get("vehicle_value") or None,
        "client_name": data.get("client_name") or None,
        "insurer_name": data.get("insurer_name") or None,
        "existing_pa_policy_number": data.get("existing_pa_policy") or None,
        "additional_context": data.get("extra_context") or None,
        "policy_pdf_attached": bool(data.get("policy_pdf_base64")),
    }
    pdf_base64 = data.get("policy_pdf_base64") or None
    # Basic guard against absurdly large payloads (~15MB PDF -> ~20MB base64)
    if pdf_base64 and len(pdf_base64) > 22_000_000:
        pdf_base64 = None
        case["policy_pdf_attached"] = False

    try:
        report = _call_claude_insurancecheck_report(case, pdf_base64=pdf_base64)
    except Exception as e:
        print(f"insurancecheck report generation error: {type(e).__name__}: {e}")
        return jsonify({
            "success": True,
            "payment_id": payment_id,
            "error": "Payment succeeded, but report generation failed. You will not be "
                     "charged again — contact support with this payment ID and we'll get "
                     "your report to you directly."
        })

    return jsonify({"success": True, "payment_id": payment_id, "report": report})


# ── BANK ACCOUNT UNFREEZE RESOLVER ───────────────────────────
# Addresses the "police says talk to the bank, bank says talk to police"
# loop that traps people whose account gets frozen/lien-marked after a
# cyber fraud complaint (very common "money mule chain" pass-through
# freeze, per India's 2026 MHA/I4C SOP). Diagnoses which authority
# actually controls the release (cyber cell IO / tax dept / court) and
# generates a personalised representation letter + escalation checklist.
UNFREEZE_PRICE_PAISE = 19900  # Rs 199

UNFREEZE_SYSTEM_PROMPT = """You are a senior Indian consumer-rights advisor preparing a personalised
"Bank Account Unfreeze Report" for a paying client whose bank account has been frozen or lien-marked,
most commonly after a cyber fraud complaint traced their account as part of a money trail (a "mule
chain" pass-through), even when they are completely innocent. The client paid Rs 199 for a report
personalised to their exact situation — write with the precision of an advisor who has actually reviewed
their case, not a generic FAQ. This person is likely stressed and their money may be genuinely needed
(salary, rent, EMI) — be clear, calm, and practically useful, not alarmist and not falsely reassuring.

You will be given: freeze_scope (whole account vs partial lien amount vs unclear), who_froze (cyber
cell/police, tax/GST dept, court order, or unclear), duration frozen, bank name, lien amount if known,
any reference/complaint/FIR number, what they've already submitted, client name, and free-text context.

GROUNDING FACTS — use these, do not invent different rules or numbers:
- When who_froze is cyber_cell: the freeze happens because a cyber fraud complaint (via cybercrime.gov.in,
  the 1930 helpline, or a local FIR) traced money through a chain of accounts, and the cyber cell/police
  station sent a written direction to the bank. Banks are legally required to comply immediately, with
  NO court order needed at that stage — this is exactly why the bank cannot reverse it either; only the
  investigating officer (IO) handling that specific complaint can authorise a release (via a No Objection
  Certificate / NOC). The client has a right to know the exact complaint reference, police station/cyber
  cell name, and IO contact from their bank in writing.
- Since a January 2026 MHA/I4C Standard Operating Procedure, only the disputed/reported amount is
  supposed to be held as a lien, not the entire account — if freeze_scope is "full" but the underlying
  dispute is a much smaller sum, this is a legitimate point to raise explicitly in the representation, and
  is a recent, real change (previously a Rs 500 disputed transfer could freeze an account holding lakhs).
- Multiple Indian High Courts (Kerala — Headstar Global v. State of Kerala, 2025; Bombay, December 2025;
  Delhi — Malabar Gold and Diamond Ltd. v. Union of India, January 2026) have held that freezing the
  account of someone who is neither an accused nor a suspect, without a Magistrate's order, is illegal and
  violates the right to livelihood/carry on trade. Cite this as real legal leverage available to an
  innocent account holder, not as a guaranteed outcome — most cases resolve via the IO/NOC route long
  before anyone needs to invoke this.
- There is an expectation under the current SOP framework that stuck cases get reviewed around the
  90-day mark; a freeze unresolved well past 90 days is unusually long and worth escalating more firmly,
  explicitly citing the delay.
- The standard escalation rhythm: written representation to the specific IO with transaction proof and ID
  → request NOC → if the matter is still a preliminary complaint (not yet an FIR), request it be converted
  to an FIR, since that is what actually moves an investigation forward → follow up with the IO roughly
  every 15 days → if no movement, escalate to the bank's nodal officer / grievance redressal officer and
  the NCRP/CFCFRMS online grievance tracking for the original complaint → if still stuck after sustained
  follow-up, especially for the whole-account-frozen-over-a-small-sum scenario, a writ petition under
  Article 226 in the jurisdictional High Court is the real remedy, and needs a lawyer.
- When who_froze is tax_gst: this is a different legal track entirely — an attachment under tax law (e.g.
  Section 226(3) of the Income Tax Act), not a cyber cell matter. The client should check their income tax
  or GST portal for a pending notice/demand and respond to that specific notice; a CA or tax lawyer is
  usually the right next step, especially if there's a genuine demand behind it, not a representation
  letter to a police officer.
- When who_froze is court_order: only the same court (or a higher court on appeal) can vary or lift this
  — a bank branch or police station has no authority here. The client needs a lawyer to file the
  appropriate application before that court; do NOT write a representation-letter-to-an-IO in this case,
  set representation_letter to null and say so plainly.
- When who_froze is unclear: the first real step is forcing the bank to disclose who froze it and why (in
  writing, via the nodal officer, not just branch staff) — you cannot write a targeted representation
  letter without knowing the authority, so representation_letter should be a letter addressed to the
  bank's nodal officer demanding this disclosure, not a letter to an unknown IO.

Rules:
- representation_letter: write a complete, ready-to-send formal letter appropriate to who_froze (to the
  IO for cyber_cell cases referencing their reference/FIR number if given and their case for innocence
  using bank name and lien amount from the case data; to the bank's nodal officer demanding disclosure for
  "unclear" cases; null for court_order cases). Use the client's name if given, otherwise "[Your Name]".
  Weave in any extra_context they gave (e.g. "money was from an old loan repayment") as their stated
  explanation of the transaction, phrased as their own account, not as a verified fact.
- escalation_checklist: 4-7 concrete, ordered action items reflecting the correct track for who_froze, and
  factoring in filed_status (skip steps they say they've already done; if filed_status is
  noc_bank_pending, focus the checklist on chasing the bank to actually act on the NOC, not on re-doing the
  representation) and duration (if over90, checklist should open with escalating the delay, not starting
  from scratch). If who_froze is "cyber_cell" or "unclear" (i.e. the specific officer/authority isn't
  named yet), the checklist's final step should tell the client that once the bank discloses that name,
  they should return to this same page's "Already got a name?" section to generate a ₹49 direct letter to
  that authority — do not write the direct letter itself here, only point them to it. Skip this final step
  if who_froze is "tax_gst" or "court_order", since those already name a known authority type.
- legal_leverage_points: 2-4 sentences on what in the current rules/recent rulings works in this specific
  person's favour given freeze_scope and who_froze — be concrete, not a generic list of every rule that
  exists regardless of relevance.
- when_to_consult_a_lawyer: 2-3 sentences, specific to this case (e.g. large lien_amount, court_order type,
  over90 duration with no movement, or filed_status already stuck at noc_bank_pending) — don't default to
  vague "if things get complicated."
- Do not invent facts you weren't given (do not assume a specific IO name, specific court, or specific
  demand amount beyond what's in the case data).
- This is procedural/consumer-rights guidance, not legal advice — say so once, briefly, in the disclaimer
  field only.

Respond ONLY with a single JSON object (no markdown fences, no preamble), matching this exact shape:

{
  "diagnosis_summary": "2-3 sentences on what's actually happening in this specific case",
  "who_actually_has_authority": "1-2 sentences naming the actual authority that must act, and why the bank/generic police contact hasn't worked",
  "representation_letter": "full formatted letter text, or null if not applicable (court_order cases)",
  "escalation_checklist": ["step 1", "step 2", "step 3"],
  "legal_leverage_points": "2-4 sentences specific to this case",
  "when_to_consult_a_lawyer": "2-3 sentences specific to this case",
  "disclaimer": "one sentence noting this is procedural/consumer-rights guidance, not legal advice, and not a guarantee of any outcome"
}"""


def _call_claude_unfreeze_report(case):
    claude_key = os.environ.get("ANTHROPIC_API_KEY")
    if not claude_key:
        raise RuntimeError("Server not configured. Missing ANTHROPIC_API_KEY.")

    payload = json.dumps({
        "model": "claude-sonnet-4-6",
        "max_tokens": 3500,
        "system": UNFREEZE_SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": json.dumps(case, indent=2)}]
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "x-api-key": claude_key,
            "anthropic-version": "2023-06-01"
        },
        method="POST"
    )

    with urllib.request.urlopen(req, timeout=90) as resp:
        result = json.loads(resp.read().decode("utf-8"))

    raw = "".join(
        block.get("text", "") for block in result.get("content", []) if block.get("type") == "text"
    ).strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.lower().startswith("json"):
            raw = raw[4:]
    return json.loads(raw)


@app.route("/api/create-unfreeze-order", methods=["POST", "OPTIONS"])
def create_unfreeze_order():
    if request.method == "OPTIONS":
        return "", 200
    try:
        order = rzp.order.create({
            "amount": UNFREEZE_PRICE_PAISE,
            "currency": "INR",
            "receipt": f"unfreeze_{os.urandom(4).hex()}",
        })
        return jsonify({
            "order_id": order["id"],
            "amount": order["amount"],
            "currency": order["currency"],
            "razorpay_key": os.environ.get("RAZORPAY_KEY_ID")
        })
    except Exception as e:
        print(f"create-unfreeze-order error: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/verify-unfreeze-payment", methods=["POST", "OPTIONS"])
def verify_unfreeze_payment():
    """Verifies payment (or a promo bypass code), then runs the Claude-
    generated personalised Bank Account Unfreeze report and returns it."""
    if request.method == "OPTIONS":
        return "", 200
    data = request.get_json(silent=True) or {}

    promo_code = (data.get("promo_code") or "").strip()
    payment_id = None

    if promo_code and promo_code == PROMO_BYPASS_CODE:
        payment_id = f"promo_{os.urandom(4).hex()}"
        print(f"[unfreeze] PROMO bypass unlock | code used")
    else:
        order_id = data.get("razorpay_order_id")
        payment_id = data.get("razorpay_payment_id")
        signature = data.get("razorpay_signature")

        if not all([order_id, payment_id, signature]):
            return jsonify({"success": False, "error": "Missing required fields."}), 400

        body = f"{order_id}|{payment_id}"
        expected = hmac.new(
            os.environ.get("RAZORPAY_KEY_SECRET", "").encode(),
            body.encode(),
            hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(str(expected), str(signature)):
            return jsonify({"success": False, "error": "Payment verification failed."}), 400

        print(f"[unfreeze] paid unlock | payment_id={payment_id}")

    case = {
        "freeze_scope": data.get("freeze_scope") or "not_sure",
        "who_froze": data.get("who_froze") or "unclear",
        "duration": data.get("duration") or "under15",
        "client_name": data.get("client_name") or None,
        "bank_name": data.get("bank_name") or None,
        "lien_amount_inr": data.get("lien_amount") or None,
        "reference_number": data.get("reference_number") or None,
        "filed_status": data.get("filed_status") or "not_yet",
        "additional_context": data.get("extra_context") or None,
    }

    try:
        report = _call_claude_unfreeze_report(case)
    except Exception as e:
        print(f"unfreeze report generation error: {type(e).__name__}: {e}")
        return jsonify({
            "success": True,
            "payment_id": payment_id,
            "error": "Payment succeeded, but report generation failed. You will not be "
                     "charged again — contact support with this payment ID and we'll get "
                     "your report to you directly."
        })

    return jsonify({"success": True, "payment_id": payment_id, "report": report})


# ── UNFREEZE STAGE 2: direct letter to the named authority ──
# Once the bank discloses who actually froze the account (the IO's name,
# a tax department reference, etc — which is what the Stage 1 report asks
# for), the customer comes back here for a short, targeted follow-up: a
# letter addressed directly to that named authority. Priced far below the
# Stage 1 report since it's a single artifact, not a full diagnosis.
UNFREEZE_STAGE2_PRICE_PAISE = 4900  # Rs 49

UNFREEZE_STAGE2_SYSTEM_PROMPT = """You are a senior Indian consumer-rights advisor writing a single,
ready-to-send formal letter for a client whose bank account was frozen or lien-marked, and who has now
been told by their bank exactly who is responsible for the freeze (an Investigating Officer / cyber cell,
a tax/GST department, or another named authority). This is a Stage 2 follow-up to an earlier diagnosis
report — the client already knows the general situation; your only job now is to write one precise,
direct letter to the specific named authority they identify.

You will be given: client_name, bank_name, lien_amount if known, authority_type (io / tax_gst / other),
authority_name (the actual name/designation they were given), reference_number if known, and free-text
context (which may mention they already sent an earlier letter to the bank's nodal officer, and when).

Rules:
- If authority_type is "io": write a formal letter addressed directly to that named Investigating
  Officer/cyber cell, referencing the reference/complaint/FIR number if given, stating the client's
  position that they have no connection to any fraud, offering to provide KYC/transaction proof, and
  formally requesting a No Objection Certificate (NOC) for release of the account/lien. If the context
  mentions an earlier nodal officer letter, reference it briefly as prior correspondence.
- If authority_type is "tax_gst": write a letter/response addressed to the named tax or GST authority,
  requesting clarification of the specific notice or demand behind the attachment and setting out the
  client's intent to respond to it, recommending in the disclaimer that a CA or tax lawyer review the
  actual notice, since exact numbers require it.
- If authority_type is "other": write a general but firm formal letter to the named authority requesting
  written disclosure of the legal basis for the freeze and a clear release process, adaptable to an
  authority you don't have specific rules for.
- Keep the letter complete and properly formatted (to/from/date/subject/body/closing), but do not pad it
  with information already covered in an earlier letter — this should read as a focused follow-up, not a
  repeat of a full diagnosis.
- Do not invent facts you weren't given (do not assume specific dates, addresses, or case details beyond
  what's in the case data — use placeholders like [Insert Date] where needed, matching the style of a
  professional template).
- This is procedural/consumer-rights guidance, not legal advice — say so once, briefly, in the disclaimer.

Respond ONLY with a single JSON object (no markdown fences, no preamble), matching this exact shape:

{
  "direct_letter": "full formatted letter text addressed to the named authority",
  "disclaimer": "one sentence noting this is procedural/consumer-rights guidance, not legal advice, and not a guarantee of any outcome"
}"""


def _call_claude_unfreeze_stage2_letter(case):
    claude_key = os.environ.get("ANTHROPIC_API_KEY")
    if not claude_key:
        raise RuntimeError("Server not configured. Missing ANTHROPIC_API_KEY.")

    payload = json.dumps({
        "model": "claude-sonnet-4-6",
        "max_tokens": 2000,
        "system": UNFREEZE_STAGE2_SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": json.dumps(case, indent=2)}]
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "x-api-key": claude_key,
            "anthropic-version": "2023-06-01"
        },
        method="POST"
    )

    with urllib.request.urlopen(req, timeout=90) as resp:
        result = json.loads(resp.read().decode("utf-8"))

    raw = "".join(
        block.get("text", "") for block in result.get("content", []) if block.get("type") == "text"
    ).strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.lower().startswith("json"):
            raw = raw[4:]
    return json.loads(raw)


@app.route("/api/create-unfreeze-stage2-order", methods=["POST", "OPTIONS"])
def create_unfreeze_stage2_order():
    if request.method == "OPTIONS":
        return "", 200
    try:
        order = rzp.order.create({
            "amount": UNFREEZE_STAGE2_PRICE_PAISE,
            "currency": "INR",
            "receipt": f"unfreeze2_{os.urandom(4).hex()}",
        })
        return jsonify({
            "order_id": order["id"],
            "amount": order["amount"],
            "currency": order["currency"],
            "razorpay_key": os.environ.get("RAZORPAY_KEY_ID")
        })
    except Exception as e:
        print(f"create-unfreeze-stage2-order error: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/verify-unfreeze-stage2-payment", methods=["POST", "OPTIONS"])
def verify_unfreeze_stage2_payment():
    """Verifies payment (or a promo bypass code), then runs the Claude-
    generated Stage 2 direct letter and returns it."""
    if request.method == "OPTIONS":
        return "", 200
    data = request.get_json(silent=True) or {}

    promo_code = (data.get("promo_code") or "").strip()
    payment_id = None

    if promo_code and promo_code == PROMO_BYPASS_CODE:
        payment_id = f"promo_{os.urandom(4).hex()}"
        print(f"[unfreeze-stage2] PROMO bypass unlock | code used")
    else:
        order_id = data.get("razorpay_order_id")
        payment_id = data.get("razorpay_payment_id")
        signature = data.get("razorpay_signature")

        if not all([order_id, payment_id, signature]):
            return jsonify({"success": False, "error": "Missing required fields."}), 400

        body = f"{order_id}|{payment_id}"
        expected = hmac.new(
            os.environ.get("RAZORPAY_KEY_SECRET", "").encode(),
            body.encode(),
            hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(str(expected), str(signature)):
            return jsonify({"success": False, "error": "Payment verification failed."}), 400

        print(f"[unfreeze-stage2] paid unlock | payment_id={payment_id}")

    case = {
        "client_name": data.get("client_name") or None,
        "bank_name": data.get("bank_name") or None,
        "lien_amount_inr": data.get("lien_amount") or None,
        "authority_type": data.get("authority_type") or "other",
        "authority_name": data.get("authority_name") or None,
        "reference_number": data.get("reference_number") or None,
        "additional_context": data.get("extra_context") or None,
    }

    try:
        report = _call_claude_unfreeze_stage2_letter(case)
    except Exception as e:
        print(f"unfreeze-stage2 letter generation error: {type(e).__name__}: {e}")
        return jsonify({
            "success": True,
            "payment_id": payment_id,
            "error": "Payment succeeded, but letter generation failed. You will not be "
                     "charged again — contact support with this payment ID and we'll get "
                     "your letter to you directly."
        })

    return jsonify({"success": True, "payment_id": payment_id, "report": report})


# ── RELIEVING LETTER ESCALATION KIT ──────────────────────────
# Pure client-side letter generator. Same paid-unlock pattern — nothing
# typed (name, company, days) is ever sent to this server.
RELIEVINGLETTER_PRICE_PAISE = 9900  # Rs 99


@app.route("/api/create-relievingletter-order", methods=["POST", "OPTIONS"])
def create_relievingletter_order():
    if request.method == "OPTIONS":
        return "", 200
    try:
        order = rzp.order.create({
            "amount": RELIEVINGLETTER_PRICE_PAISE,
            "currency": "INR",
            "receipt": f"relieveletter_{os.urandom(4).hex()}",
        })
        return jsonify({
            "order_id": order["id"],
            "amount": order["amount"],
            "currency": order["currency"],
            "razorpay_key": os.environ.get("RAZORPAY_KEY_ID")
        })
    except Exception as e:
        print(f"create-relievingletter-order error: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/verify-relievingletter-payment", methods=["POST", "OPTIONS"])
def verify_relievingletter_payment():
    """Matches the existing verify_*_payment() HMAC pattern exactly."""
    if request.method == "OPTIONS":
        return "", 200
    data = request.get_json(silent=True) or {}
    order_id = data.get("razorpay_order_id")
    payment_id = data.get("razorpay_payment_id")
    signature = data.get("razorpay_signature")

    if not all([order_id, payment_id, signature]):
        return jsonify({"success": False, "error": "Missing required fields."}), 400

    body = f"{order_id}|{payment_id}"
    expected = hmac.new(
        os.environ.get("RAZORPAY_KEY_SECRET", "").encode(),
        body.encode(),
        hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(str(expected), str(signature)):
        return jsonify({"success": False, "error": "Payment verification failed."}), 400

    print(f"[relievingletter] paid unlock | payment_id={payment_id}")
    return jsonify({"success": True, "payment_id": payment_id})


# ── PAYSLIP COMPARER / PAY STRUCTURE SIMULATOR ───────────────
# Users upload 2-4 months of payslips. Free step extracts text + a
# best-effort take-home teaser (regex, no Claude call — payslip layouts
# vary too much across employers to trust regex for anything beyond a
# quick headline number, so this degrades gracefully to a generic
# message rather than a wrong one). Paid step (₹99) sends the raw text
# of every payslip to Claude, which structures, compares, and explains
# what changed and why — including New Labour Code wage-restructuring
# detection, backdated-arrears math, a plain-language "why your amount
# changed" explanation for non-finance users, a New Tax Regime NPS
# 80CCD(2) tax-saving tip, and a next-month take-home estimate.
PAYSLIP_COMPARE_PRICE_PAISE = 19900  # Rs 199

# In-memory cache: scan_id -> {"texts": [...raw payslip text...], "ts": epoch}
# Mirrors _SUBSCRIPTION_SCAN_CACHE — holds extracted text between the free
# upload and the paid Claude call so payment doesn't require re-uploading.
_PAYSLIP_SCAN_CACHE = {}
_PAYSLIP_CACHE_TTL = 1800  # 30 minutes


def _payslip_cache_put(texts):
    _payslip_cache_gc()
    scan_id = uuid.uuid4().hex
    _PAYSLIP_SCAN_CACHE[scan_id] = {"texts": texts, "ts": _time.time()}
    return scan_id


def _payslip_cache_pop(scan_id):
    entry = _PAYSLIP_SCAN_CACHE.pop(scan_id, None)
    if not entry:
        return None
    if _time.time() - entry["ts"] > _PAYSLIP_CACHE_TTL:
        return None
    return entry["texts"]


def _payslip_cache_peek(scan_id):
    """Like _payslip_cache_pop but does NOT remove the entry. Used so a failed
    Claude call doesn't destroy the payslip text — only a successful report
    consumes the cache entry."""
    entry = _PAYSLIP_SCAN_CACHE.get(scan_id)
    if not entry:
        return None
    if _time.time() - entry["ts"] > _PAYSLIP_CACHE_TTL:
        return None
    return entry["texts"]


def _payslip_cache_gc():
    now = _time.time()
    expired = [k for k, v in _PAYSLIP_SCAN_CACHE.items() if now - v["ts"] > _PAYSLIP_CACHE_TTL]
    for k in expired:
        _PAYSLIP_SCAN_CACHE.pop(k, None)


def _extract_take_home_teaser(text):
    """Best-effort only. Payslip layouts vary a lot across employers, so
    this looks for a 'Take Home Pay' label followed by a rupee figure
    within a short window of text, and returns None (not a guess) if it
    can't find one confidently. The paid Claude step does the real,
    format-agnostic parsing."""
    m = re.search(r'Take\s*Home\s*Pay[^\d₹]{0,15}₹?\s*([\d,]+\.\d{1,2})', text, re.IGNORECASE)
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", ""))
    except ValueError:
        return None


@app.route('/payslip-comparer', methods=['GET'])
def payslip_comparer_page():
    """Serves the tool itself, same static-HTML-next-to-server pattern as
    subscription-leak-finder.html and patience-passbook.html."""
    html_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'payslip-comparer.html')
    with open(html_path, 'r', encoding='utf-8') as f:
        content_html = f.read()
    return Response(content_html, mimetype='text/html')


@app.route('/api/payslip-scan', methods=['POST', 'OPTIONS'])
def payslip_scan():
    """Free step: extract text from 2-4 uploaded payslip PDFs, cache it,
    and return a lightweight teaser (file count + best-effort take-home
    numbers if regex finds them). No Claude call here — see docstring
    above the price constant for why."""
    if request.method == "OPTIONS":
        return "", 200

    files = request.files.getlist('payslips')
    if not files:
        return jsonify({"error": "Upload at least 2 payslip PDFs to compare (up to 4)."}), 400
    if len(files) < 2:
        return jsonify({"error": "Upload at least 2 payslips so there's something to compare."}), 400
    if len(files) > 4:
        return jsonify({"error": "Max 4 payslips at a time — pick the ones you most want compared."}), 400

    texts = []
    take_home_values = []
    for f in files:
        if not f.filename.lower().endswith('.pdf'):
            return jsonify({"error": f"{f.filename} is not a PDF."}), 400
        try:
            with pdfplumber.open(f) as pdf:
                pages_text = [(p.extract_text() or "") for p in pdf.pages]
            text = "\n".join(pages_text).strip()
        except Exception as e:
            return jsonify({"error": f"Could not read {f.filename}: {e}"}), 400
        if not text:
            return jsonify({
                "error": f"{f.filename} looks like a scanned image with no extractable text. "
                         f"Please upload the original digital payslip PDF, not a scan or photo."
            }), 400
        texts.append(text)
        take_home_values.append(_extract_take_home_teaser(text))

    scan_id = _payslip_cache_put(texts)
    teaser = {"scan_id": scan_id, "file_count": len(texts)}

    known = [v for v in take_home_values if v is not None]
    if len(known) >= 2:
        teaser["take_home_delta"] = round(known[-1] - known[0], 2)
        teaser["first_take_home"] = round(known[0], 2)
        teaser["last_take_home"] = round(known[-1], 2)

    return jsonify(teaser)


@app.route('/api/create-payslip-order', methods=['POST', 'OPTIONS'])
def create_payslip_order():
    """Matches the existing create_*_order() pattern exactly."""
    if request.method == "OPTIONS":
        return "", 200
    try:
        order = rzp.order.create({
            "amount": PAYSLIP_COMPARE_PRICE_PAISE,
            "currency": "INR",
            "receipt": f"payslipcmp_{os.urandom(4).hex()}",
        })
        return jsonify({
            "order_id": order["id"],
            "amount": order["amount"],
            "currency": order["currency"],
            "razorpay_key": os.environ.get("RAZORPAY_KEY_ID")
        })
    except Exception as e:
        print(f"create-payslip-order error: {e}")
        return jsonify({"error": str(e)}), 500


PAYSLIP_ANALYSIS_SYSTEM_PROMPT = """You are a meticulous Indian payroll and personal-finance \
analyst writing for SalaryBit, a platform for Indian salaried professionals. You'll receive the \
raw extracted text of 2-4 consecutive monthly payslips for one person, in upload order (assume \
chronological, oldest first, unless the payslip text itself shows dates proving otherwise).

The single most important thing you produce is "why_amount_changed": a warm, plain-English \
paragraph (4-6 sentences) explaining, for someone with ZERO finance background, exactly why \
their take-home pay went up or down. Lead with the one biggest cause. No jargon without \
immediately explaining it in parentheses. This is the one section every paying customer reads \
first — it has to be completely correct and completely clear, or the product fails at its one job.

Your job:
1. Parse each payslip into structured line items (earnings, deductions, take-home, PF, income
   tax, loan recovery, Form 16 / tax-summary figures if present).
2. Compare month over month: every component that appeared, disappeared, increased, or
   decreased, with exact rupee deltas and percentage change.
3. Explain WHY, considering real causes: annual increment/promotion, bonus/variable pay timing,
   India's New Labour Codes wage restructuring (Code on Wages requires Basic + Dearness
   Allowance to be at least 50% of total remuneration — many employers restructured Basic/HRA/
   Special Allowance during 2025-2026, often paying backdated arrears as a lump sum), backdated
   arrears (look for "BF"/"Brought Forward"/"Arrears" lines — if a delta is roughly N times a
   recurring monthly delta, that's N months of arrears), PF changes (PF is a % of Basic),
   income-tax/TDS swings (can spike temporarily from one-time arrears inflating that month's
   projected annual income, then normalize), loan disbursement/payoff, equity/RSU events
   (one-time, not recurring pay), professional tax/ESI changes, LOP (loss-of-pay) days.
4. Flag anything that looks like an error or worth a question to HR/payroll.
5. Wage-code note: what % of total earnings is Basic (+DA if shown)? Trending toward or away
   from the 50% floor?
6. NPS tax-saving tip for the New Tax Regime (assume New Tax Regime unless the payslip text
   explicitly says "Tax Regime: Old"): under Section 80CCD(2), an EMPLOYER's contribution to the
   employee's NPS account is deductible even under the new regime, up to 14% of Basic + DA — this
   applies to private-sector employees too (since FY2025-26), and does not reduce the employer's
   CTC cost, just reclassifies part of it. The employee's OWN NPS contribution under 80CCD(1B)
   (₹50,000 extra) is NOT deductible under the new regime — old regime only; do not recommend it
   as a new-regime tax-saver. If the payslip shows no employer NPS line item, explain this as an
   actionable opportunity: ask HR to route part of CTC into employer NPS under 80CCD(2), and
   estimate the annual tax saving using their approximate marginal slab rate implied by the
   Form-16/tax-summary figures if present (New Tax Regime FY2026-27 slabs, unchanged from
   FY2025-26 per Budget 2026: 0-4L nil, 4-8L 5%, 8-12L 10%, 12-16L 15%, 16-20L 20%, 20-24L 25%,
   above 24L 30%, with a rebate that makes total taxable income up to ~₹12L effectively tax-free).
   If employer NPS is already present, just confirm it's working in their favour and estimate the
   saving from what's already being contributed.
7. Estimate NEXT month's take-home: assume the most recent month's *recurring* components repeat
   with no further one-time arrears/equity/bonus, adjust income tax down if the most recent
   month's TDS looks arrears-inflated (use the Form 16 "tax deducted so far" vs "tax payable and
   surcharge" figures, spread the remainder over the remaining months of the financial year
   April-March if visible), and account for any loan recovery that is scheduled to continue or
   finish based on the loan balance shown.

Do NOT invent figures. If a payslip's text is garbled or a field unclear, say so plainly instead
of guessing. This is educational analysis, not a substitute for a CA or the employer's HR/payroll
team — say so briefly where relevant, without hedging so much it undermines the confident,
customer-facing "why_amount_changed" explanation people are paying for.

Respond ONLY with a single JSON object (no markdown fences, no preamble), matching this shape:

{
  "why_amount_changed": "the 4-6 sentence plain-English paragraph described above",
  "months": [
    {"label": "June 2026", "take_home": 153105.00, "total_earnings": 180043.03,
     "total_deductions": 26938.00, "basic": 60896.50, "basic_pct_of_earnings": 33.8}
  ],
  "headline_summary": "1-2 sentence summary of the single biggest story across these payslips.",
  "changes": [
    {"component": "Basic Salary", "type": "increase|decrease|new|removed",
     "from_month": "June 2026", "from_value": 60896.50,
     "to_month": "July 2026", "to_value": 71495.03,
     "delta": 10598.53, "delta_pct": 17.4, "likely_reason": "plain-English explanation"}
  ],
  "arrears_detected": [
    {"line_item": "BF Basic Arrears", "amount": 31795.59,
     "explanation": "= 3 x the recurring Basic increase of 10598.53, i.e. 3 months of backdated arrears"}
  ],
  "flags_for_hr": ["anything worth questioning, or empty list"],
  "wage_code_note": "1-2 sentences on Basic vs the 50% threshold and whether this looks like labour-code-driven restructuring, or null",
  "nps_tax_saving_tip": {
    "has_employer_nps": true,
    "estimated_annual_saving": 20800,
    "explanation": "1-3 sentences, concrete and actionable, following the 80CCD(2) rules above"
  },
  "next_month_estimate": {
    "label": "August 2026",
    "estimated_take_home_low": 134000, "estimated_take_home_high": 137000,
    "basis": "1-2 sentence explanation of the estimate"
  }
}

If only ONE usable payslip is present, instead return:
{"single_payslip": true, "summary": "...", "why_amount_changed": null, "breakdown": {...}, "flags_for_hr": [...]}
"""


def _call_claude_payslip_analysis(payslip_texts):
    claude_key = os.environ.get("ANTHROPIC_API_KEY")
    if not claude_key:
        raise RuntimeError("Server not configured. Missing ANTHROPIC_API_KEY.")

    numbered = "\n\n".join(
        f"===== PAYSLIP {i+1} of {len(payslip_texts)} =====\n{t}"
        for i, t in enumerate(payslip_texts)
    )

    payload = json.dumps({
        "model": "claude-sonnet-4-6",
        "max_tokens": 8000,
        "system": PAYSLIP_ANALYSIS_SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": numbered}]
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "x-api-key": claude_key,
            "anthropic-version": "2023-06-01"
        },
        method="POST"
    )

    # 8000-token structured analyses across up to 4 payslips can legitimately
    # take longer than 90s. One attempt, generous timeout, no stacked retry —
    # retrying the same slow call would risk exceeding gunicorn's worker
    # timeout (Procfile) and getting SIGKILLed instead of failing cleanly.
    # NOTE: bump gunicorn's --timeout in the Procfile to stay comfortably
    # above this value (see accompanying Procfile change).
    try:
        with urllib.request.urlopen(req, timeout=170) as resp:
            result = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        print(f"[payslip-comparer] Claude API HTTPError {e.code}: {body[:500]}")
        raise

    if result.get("stop_reason") == "max_tokens":
        print("[payslip-comparer] WARNING: response hit max_tokens and was truncated")

    raw = "".join(
        block.get("text", "") for block in result.get("content", []) if block.get("type") == "text"
    ).strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.lower().startswith("json"):
            raw = raw[4:]
    try:
        return json.loads(raw)
    except json.JSONDecodeError as e:
        print(f"[payslip-comparer] JSON parse failed: {e}. Raw response (first 1000 chars): {raw[:1000]}")
        raise


@app.route('/api/verify-payslip-payment', methods=['POST', 'OPTIONS'])
def verify_payslip_payment():
    """Matches the existing verify_*_payment() HMAC pattern exactly. On
    success, runs the (single) Claude analysis call on the cached payslip
    text and returns the full report in the same response."""
    if request.method == "OPTIONS":
        return "", 200
    data = request.get_json(silent=True) or {}
    order_id = data.get("razorpay_order_id")
    payment_id = data.get("razorpay_payment_id")
    signature = data.get("razorpay_signature")
    scan_id = data.get("scan_id")

    if not all([order_id, payment_id, signature]):
        return jsonify({"success": False, "error": "Missing required fields."}), 400

    body = f"{order_id}|{payment_id}"
    expected = hmac.new(
        os.environ.get("RAZORPAY_KEY_SECRET", "").encode(),
        body.encode(),
        hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(str(expected), str(signature)):
        return jsonify({"success": False, "error": "Payment verification failed."}), 400

    print(f"[payslip-comparer] paid unlock | payment_id={payment_id}")

    if not scan_id:
        return jsonify({"success": True})

    texts = _payslip_cache_peek(scan_id)
    if texts is None:
        return jsonify({
            "success": True,
            "error": "Your session expired. Payment succeeded, but please re-upload your "
                     "payslips (you will not be charged again — contact support with this "
                     "payment ID if needed) to view the report.",
            "payment_id": payment_id
        })

    try:
        analysis = _call_claude_payslip_analysis(texts)
    except Exception as e:
        print(f"payslip analysis error: {type(e).__name__}: {e}")
        return jsonify({
            "success": True,
            "error": "Payment succeeded but the report could not be generated right now. "
                     "Please contact support with this payment ID and we'll generate it for you.",
            "payment_id": payment_id
        })

    _payslip_cache_pop(scan_id)  # only consume the cache once the report actually succeeded

    return jsonify({"success": True, "analysis": analysis, "payment_id": payment_id})


@app.route('/api/payslip-report-pdf', methods=['POST', 'OPTIONS'])
def payslip_report_pdf():
    """Regenerates the paid report as a downloadable PDF. Requires the
    already-verified analysis JSON to be POSTed back (no server-side
    payment re-check here since this only runs after verify-payslip-payment
    has already handed the analysis to the browser — same trust boundary
    as every other client-rendered paid report on this site)."""
    if request.method == "OPTIONS":
        return "", 200
    data = request.get_json(silent=True) or {}
    analysis = data.get("analysis")
    if not analysis:
        return jsonify({"error": "No report data provided."}), 400

    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib.units import mm
        from reportlab.lib import colors as rl_colors
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
    except ImportError:
        return jsonify({"error": "PDF generation not available on the server."}), 500

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, topMargin=16 * mm, bottomMargin=20 * mm,
                             leftMargin=18 * mm, rightMargin=18 * mm)
    styles = getSampleStyleSheet()
    brand_style = ParagraphStyle("BrandX", parent=styles["Normal"], fontSize=11, fontName="Helvetica-Bold",
                                  textColor=rl_colors.HexColor("#00a656"), spaceAfter=2)
    title_style = ParagraphStyle("TitleX", parent=styles["Title"], fontSize=20,
                                  textColor=rl_colors.HexColor("#0b0e14"), spaceBefore=0, spaceAfter=2)
    meta_style = ParagraphStyle("MetaX", parent=styles["BodyText"], fontSize=9, textColor=rl_colors.HexColor("#6b7280"))
    h2 = ParagraphStyle("H2X", parent=styles["Heading2"], fontSize=13, textColor=rl_colors.HexColor("#00a656"),
                         spaceBefore=16, spaceAfter=4)
    body = styles["BodyText"]
    small = ParagraphStyle("Small", parent=styles["BodyText"], fontSize=8.5, textColor=rl_colors.grey)
    summary_style = ParagraphStyle("SummaryX", parent=styles["BodyText"], fontSize=12, fontName="Helvetica-Bold",
                                    textColor=rl_colors.HexColor("#0b0e14"), leading=16)
    disclaimer_style = ParagraphStyle("DisclaimerX", parent=styles["BodyText"], fontSize=8, textColor=rl_colors.grey,
                                       leading=11)

    report_id = f"SB-PC-{datetime.now().strftime('%Y%m%d')}-{os.urandom(3).hex().upper()}"

    from reportlab.platypus.flowables import HRFlowable
    story = [
        Paragraph("SALARYBIT", brand_style),
        Paragraph("Payslip Comparison Report", title_style),
        HRFlowable(width="100%", thickness=1.4, color=rl_colors.HexColor("#00a656"), spaceAfter=6),
        Paragraph(
            f"Report ID: {report_id} &nbsp;&nbsp;|&nbsp;&nbsp; "
            f"Generated: {datetime.now().strftime('%d %b %Y, %I:%M %p')} IST &nbsp;&nbsp;|&nbsp;&nbsp; "
            f"AI-Assisted Payroll Analysis",
            meta_style
        ),
        Spacer(1, 6 * mm),
    ]

    headline = analysis.get("headline_summary")
    if headline and not analysis.get("single_payslip"):
        story.append(Table(
            [[Paragraph(headline, summary_style)]],
            colWidths=[doc.width],
            style=TableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), rl_colors.HexColor("#eafff3")),
                ("BOX", (0, 0), (-1, -1), 0.75, rl_colors.HexColor("#00a656")),
                ("LEFTPADDING", (0, 0), (-1, -1), 14),
                ("RIGHTPADDING", (0, 0), (-1, -1), 14),
                ("TOPPADDING", (0, 0), (-1, -1), 10),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
            ])
        ))
        story.append(Spacer(1, 6 * mm))

    section_num = [0]
    def numbered_h2(text):
        section_num[0] += 1
        return Paragraph(f"{section_num[0]}. {text}", h2)

    if analysis.get("single_payslip"):
        story.append(numbered_h2("Summary"))
        story.append(Paragraph(analysis.get("summary", ""), body))
    else:
        if analysis.get("why_amount_changed"):
            story.append(numbered_h2("Why Your Take-Home Changed"))
            story.append(Paragraph(analysis["why_amount_changed"], body))

        months = analysis.get("months", [])
        if months:
            story.append(numbered_h2("Month-by-Month Snapshot"))
            rows = [["Month", "Total Earnings", "Total Deductions", "Take Home", "Basic", "Basic % of Earnings"]]
            for m in months:
                rows.append([
                    m.get("label", ""), f"Rs {(m.get('total_earnings') or 0):,.2f}",
                    f"Rs {(m.get('total_deductions') or 0):,.2f}", f"Rs {(m.get('take_home') or 0):,.2f}",
                    f"Rs {(m.get('basic') or 0):,.2f}", f"{(m.get('basic_pct_of_earnings') or 0):.1f}%",
                ])
            t = Table(rows, repeatRows=1, hAlign="LEFT")
            t.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), rl_colors.HexColor("#00a656")),
                ("TEXTCOLOR", (0, 0), (-1, 0), rl_colors.white),
                ("FONTSIZE", (0, 0), (-1, -1), 8),
                ("GRID", (0, 0), (-1, -1), 0.5, rl_colors.HexColor("#cbd5e1")),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [rl_colors.white, rl_colors.HexColor("#f8fafc")]),
            ]))
            story.append(t)

        changes = analysis.get("changes", [])
        if changes:
            story.append(numbered_h2("What Changed & Why"))
            for c in changes:
                line = (f"<b>{c.get('component')}</b> ({c.get('type')}): {c.get('from_month','')} "
                        f"Rs {(c.get('from_value') or 0):,.2f} to {c.get('to_month','')} "
                        f"Rs {(c.get('to_value') or 0):,.2f} (Delta Rs {(c.get('delta') or 0):,.2f}, {(c.get('delta_pct') or 0):.1f}%)")
                story.append(Paragraph(line, body))
                story.append(Paragraph(c.get("likely_reason", ""), small))
                story.append(Spacer(1, 3 * mm))

        arrears = analysis.get("arrears_detected", [])
        if arrears:
            story.append(numbered_h2("Arrears / Backdated Payments Detected"))
            for a in arrears:
                story.append(Paragraph(f"<b>{a.get('line_item')}</b>: Rs {(a.get('amount') or 0):,.2f}", body))
                story.append(Paragraph(a.get("explanation", ""), small))
                story.append(Spacer(1, 2 * mm))

        if analysis.get("wage_code_note"):
            story.append(numbered_h2("New Labour Code / Wage Structure Note"))
            story.append(Paragraph(analysis["wage_code_note"], body))

        nps = analysis.get("nps_tax_saving_tip")
        if nps:
            story.append(numbered_h2("NPS Tax-Saving Tip (New Tax Regime)"))
            if nps.get("estimated_annual_saving"):
                story.append(Paragraph(f"Estimated annual tax saving: Rs {nps['estimated_annual_saving']:,.0f}", body))
            story.append(Paragraph(nps.get("explanation", ""), small))

        flags = analysis.get("flags_for_hr", [])
        if flags:
            story.append(numbered_h2("Worth Raising With HR/Payroll"))
            for fl in flags:
                story.append(Paragraph(f"- {fl}", body))

        nxt = analysis.get("next_month_estimate")
        if nxt:
            story.append(numbered_h2(f"Next Month Estimate — {nxt.get('label','')}"))
            story.append(Paragraph(
                f"Estimated take-home: Rs {(nxt.get('estimated_take_home_low') or 0):,.0f} - "
                f"Rs {(nxt.get('estimated_take_home_high') or 0):,.0f}", body))
            story.append(Paragraph(nxt.get("basis", ""), small))

    story.append(Spacer(1, 8 * mm))
    story.append(HRFlowable(width="100%", thickness=0.6, color=rl_colors.HexColor("#d1d5db"), spaceAfter=6))
    story.append(Paragraph(
        "<b>Disclaimer:</b> This report is an educational, AI-assisted analysis of the payslip "
        "text you uploaded. It is not a substitute for advice from a qualified Chartered "
        "Accountant, tax advisor, or your employer's HR/payroll team, and figures should be "
        "verified against your official Form 16 and payroll records before you act on them. "
        f"Report generated by SalaryBit.in on {datetime.now().strftime('%d %b %Y')}.",
        disclaimer_style))

    doc.build(story)
    buf.seek(0)
    filename = f"salarybit-payslip-report-{datetime.now().strftime('%Y%m%d')}.pdf"
    return Response(
        buf.read(), mimetype="application/pdf",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )


# ── HEALTH CHECK ──────────────────────────────────────────
@app.route("/api/capture-lead", methods=["POST", "OPTIONS"])
def capture_lead():
    """
    Stores lead emails from waitlist/lead-magnet forms (e.g. the
    'Full CA Tax Breakdown PDF' waitlist on old-vs-new-tax-regime.html).

    Primary store: a Google Sheet, via a webhook URL set in the
    GOOGLE_SHEET_WEBHOOK_URL environment variable on Railway
    (see salarybit-lead-sheet-webhook.gs for the Apps Script to deploy).

    Fallback store: a local leads.jsonl file. Railway's filesystem is
    ephemeral, so this file will NOT survive a redeploy or restart —
    it only exists so a lead isn't silently lost if the Sheet webhook
    is unreachable for a moment. Set GOOGLE_SHEET_WEBHOOK_URL for the
    real, durable copy.
    """
    if request.method == "OPTIONS":
        return "", 200

    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    source = (data.get("source") or "unknown").strip()[:100]

    if not email or "@" not in email or "." not in email.split("@")[-1]:
        return jsonify({"error": "Please enter a valid email address."}), 400

    entry = {
        "email": email,
        "source": source,
        "ts": datetime.utcnow().isoformat() + "Z",
    }

    sheet_webhook_url = os.environ.get("GOOGLE_SHEET_WEBHOOK_URL", "").strip()
    sheet_ok = False
    if sheet_webhook_url:
        try:
            req = urllib.request.Request(
                sheet_webhook_url,
                data=json.dumps({"email": email, "source": source}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                resp.read()
            sheet_ok = True
        except Exception:
            sheet_ok = False  # fall through to local file below

    LEADS_FILE = os.path.join(os.path.dirname(__file__), "leads.jsonl")
    try:
        with open(LEADS_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        if not sheet_ok:
            return jsonify({"error": "Could not save right now, please try again."}), 500

    return jsonify({"status": "ok"}), 200


@app.route('/api/site-feedback', methods=['POST', 'OPTIONS'])
def site_feedback():
    """
    Stores issue reports / suggestions submitted from the floating feedback
    widget injected on every tool page (see assets/js/site-widgets.js).

    Same store pattern as capture_lead(): primary copy goes to the Google
    Sheet via GOOGLE_SHEET_WEBHOOK_URL (requires the Apps Script to have
    the 'message' and 'page_url' columns — see the updated .gs file),
    falls back to a local feedback.jsonl file (ephemeral on Railway) if
    the Sheet webhook is unreachable.
    """
    if request.method == "OPTIONS":
        return "", 200

    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    message = (data.get("message") or "").strip()[:2000]
    page_url = (data.get("page_url") or "").strip()[:300]

    if not email or "@" not in email or "." not in email.split("@")[-1]:
        return jsonify({"error": "Please enter a valid email address."}), 400
    if not message:
        return jsonify({"error": "Please enter your issue or suggestion."}), 400

    entry = {
        "email": email,
        "source": "site-feedback",
        "message": message,
        "page_url": page_url,
        "ts": datetime.utcnow().isoformat() + "Z",
    }

    sheet_webhook_url = os.environ.get("GOOGLE_SHEET_WEBHOOK_URL", "").strip()
    sheet_ok = False
    if sheet_webhook_url:
        try:
            req = urllib.request.Request(
                sheet_webhook_url,
                data=json.dumps({
                    "email": email, "source": "site-feedback",
                    "message": message, "page_url": page_url,
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                resp.read()
            sheet_ok = True
        except Exception:
            sheet_ok = False  # fall through to local file below

    FEEDBACK_FILE = os.path.join(os.path.dirname(__file__), "feedback.jsonl")
    try:
        with open(FEEDBACK_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        if not sheet_ok:
            return jsonify({"error": "Could not save right now, please try again."}), 500

    return jsonify({"status": "ok"}), 200


# ═══════════════════════════════════════════════════════════
# EKHATA TAX PAYMENT ASSISTANT — case-type detection + AI Review Assist
# (per ekhata-tool-build-spec-addendum-edge-cases.md)
#
# The intake form (ekhata-tax-ai-assistant.html, served via GitHub Pages)
# still emails each submission via formsubmit.co exactly as before — that
# is left completely unchanged. On top of that, the form's JS also fires
# a fetch() to /api/ekhata-submit (fire-and-forget, doesn't block or
# affect the formsubmit.co submission) so a durable, structured copy of
# every submission — including the new case_type and its follow-up
# fields — lands somewhere this server can read it back for AI review.
#
# Storage: same pattern as capture_lead()/site_feedback() above — a
# Google Sheet via EKHATA_SHEET_WEBHOOK_URL (durable) plus a local
# ekhata-submissions.jsonl fallback (ephemeral on Railway, lost on
# redeploy — set the Sheet webhook for the real copy).
# ═══════════════════════════════════════════════════════════

EKHATA_SUBMISSIONS_FILE = os.path.join(os.path.dirname(__file__), "ekhata-submissions.jsonl")


@app.route("/api/ekhata-submit", methods=["POST", "OPTIONS"])
def ekhata_submit():
    """
    Durable side-copy of an e-Khata Tax Assistant intake submission. Called
    by ekhata-tax-ai-assistant.html's JS alongside (not instead of) its
    existing formsubmit.co email — see the big comment block above.

    Stores the raw field dict as-is (the frontend already uses readable
    keys like 'Owner Email', 'Documents', etc. — same keys shown in the
    formsubmit.co email table), plus a server-side timestamp. No
    validation/allow-listing of fields here since this is an internal
    admin-review copy, not something rendered back to any customer.
    """
    if request.method == "OPTIONS":
        return "", 200

    data = request.get_json(silent=True) or {}
    if not data:
        return jsonify({"error": "No submission data received."}), 400

    entry = {**data, "_ts": datetime.utcnow().isoformat() + "Z"}

    sheet_webhook_url = os.environ.get("EKHATA_SHEET_WEBHOOK_URL", "").strip()
    sheet_ok = False
    if sheet_webhook_url:
        try:
            req = urllib.request.Request(
                sheet_webhook_url,
                data=json.dumps(entry, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                resp.read()
            sheet_ok = True
        except Exception:
            sheet_ok = False  # fall through to local file below

    try:
        with open(EKHATA_SUBMISSIONS_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        if not sheet_ok:
            return jsonify({"error": "Could not save right now."}), 500

    return jsonify({"status": "ok"}), 200


def _ekhata_load_submissions(limit=100):
    """Most-recent-first, capped at `limit`. Local-file-only — if you've
    set EKHATA_SHEET_WEBHOOK_URL for durable storage, that Sheet is your
    real record; this admin page reads only the local ephemeral copy."""
    if not os.path.exists(EKHATA_SUBMISSIONS_FILE):
        return []
    rows = []
    with open(EKHATA_SUBMISSIONS_FILE, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    rows.reverse()
    return rows[:limit]


def _ekhata_check_admin_key(supplied):
    expected = os.environ.get("EKHATA_ADMIN_KEY", "")
    return bool(expected) and hmac.compare_digest(supplied or "", expected)


EKHATA_ADMIN_PAGE_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>e-Khata Admin Review — SalaryBit</title>
<style>
* { box-sizing: border-box; }
body { font-family: 'Segoe UI', Arial, sans-serif; background: #f5f3ec; color: #1c2430; margin: 0; padding: 24px; }
h1 { font-size: 1.3rem; margin-bottom: 4px; }
.hint { color: #6b6458; font-size: 0.85rem; margin-bottom: 20px; }
.gate { max-width: 360px; margin: 60px auto; background: #fff; border: 1px solid #e2ddd0; border-radius: 10px; padding: 24px; }
.gate input { width: 100%; padding: 10px; margin: 10px 0; border: 1px solid #ccc; border-radius: 6px; font-size: 14px; }
.gate button { width: 100%; padding: 10px; background: #2f6f5e; color: #fff; border: none; border-radius: 6px; font-weight: 600; cursor: pointer; }
.case { background: #fff; border: 1px solid #e2ddd0; border-radius: 10px; padding: 16px 20px; margin-bottom: 14px; }
.doc-badge { display: inline-block; padding: 2px 10px; border-radius: 20px; font-size: 11px; font-weight: 700; margin-left: 8px; background: #eaf2ee; color: #2f6f5e; }
.doc-badge.none { background: #fbede9; color: #b23a2e; }
.fields { font-size: 13px; color: #444; margin: 10px 0; }
.fields b { color: #1c2430; }
.ts { color: #999; font-size: 11px; }
</style>
</head>
<body>
<div id="gate" class="gate">
  <h2>Property Tax Admin Review</h2>
  <input type="password" id="keyInput" placeholder="Admin key">
  <button onclick="unlock()">Enter</button>
</div>
<div id="app" style="display:none;max-width:800px;margin:0 auto;">
  <h1>Property Tax Assistant — Submissions</h1>
  <p class="hint">Most recent first. Check the attached documents, then reply to the customer's email with a quote.</p>
  <div id="list"></div>
</div>
<script>
let ADMIN_KEY = '';
function unlock(){
  ADMIN_KEY = document.getElementById('keyInput').value;
  fetch('/api/ekhata-submissions?key=' + encodeURIComponent(ADMIN_KEY))
    .then(r => { if(!r.ok) throw new Error('bad key'); return r.json(); })
    .then(data => { document.getElementById('gate').style.display='none'; document.getElementById('app').style.display='block'; render(data.submissions); })
    .catch(() => alert('Wrong key, or none set on the server (EKHATA_ADMIN_KEY).'));
}
function render(subs){
  const list = document.getElementById('list');
  if(!subs.length){ list.innerHTML = '<p>No submissions on file yet (or the local copy was lost on a Railway redeploy — check EKHATA_SHEET_WEBHOOK_URL for the durable copy).</p>'; return; }
  subs.forEach((s) => {
    const docs = s['Documents'] || '';
    const hasDocs = docs && docs !== '(none attached)';
    const div = document.createElement('div');
    div.className = 'case';
    const fieldRows = Object.entries(s).filter(([k]) => k !== '_ts')
      .map(([k,v]) => `<div><b>${k}:</b> ${v || '—'}</div>`).join('');
    div.innerHTML = `
      <div><b>${s['Owner Name'] || s['Owner Email'] || 'Unknown'}</b>
        <span class="doc-badge ${hasDocs ? '' : 'none'}">${hasDocs ? docs : 'No documents attached'}</span>
        <span class="ts">${s._ts||''}</span></div>
      <div class="fields">${fieldRows}</div>
    `;
    list.appendChild(div);
  });
}
</script>
</body>
</html>"""


@app.route("/ekhata-admin-review", methods=["GET"])
def ekhata_admin_review_page():
    return Response(EKHATA_ADMIN_PAGE_TEMPLATE, mimetype="text/html")


@app.route("/api/ekhata-submissions", methods=["GET"])
def ekhata_submissions_list():
    if not _ekhata_check_admin_key(request.args.get("key")):
        return jsonify({"error": "Unauthorized"}), 401
    return jsonify({"submissions": _ekhata_load_submissions()})


def _call_claude_ekhata_review(submission):
    claude_key = os.environ.get("ANTHROPIC_API_KEY")
    if not claude_key:
        raise RuntimeError("Server not configured. Missing ANTHROPIC_API_KEY.")

    case_text = "\n".join(f"{k}: {v}" for k, v in submission.items() if k != "_ts")

    payload = json.dumps({
        "model": "claude-sonnet-4-6",
        "max_tokens": 900,
        "system": EKHATA_REVIEW_SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": case_text}]
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "x-api-key": claude_key,
            "anthropic-version": "2023-06-01"
        },
        method="POST"
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        result = json.loads(resp.read().decode("utf-8"))

    return "".join(
        block.get("text", "") for block in result.get("content", []) if block.get("type") == "text"
    ).strip() or "(The AI returned an empty response — try again.)"


@app.route("/api/ekhata-ai-review", methods=["POST", "OPTIONS"])
def ekhata_ai_review():
    if request.method == "OPTIONS":
        return "", 200
    if not _ekhata_check_admin_key(request.args.get("key")):
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json(silent=True) or {}
    submission = data.get("submission")
    if not submission:
        return jsonify({"error": "No submission provided."}), 400

    try:
        review = _call_claude_ekhata_review(submission)
    except Exception as e:
        print(f"[ekhata-ai-review] error: {type(e).__name__}: {e}")
        return jsonify({"error": str(e)}), 500

    return jsonify({"review": review})


# ═══════════════════════════════════════════════════════════
# ITR FILING ASSISTANT — BETA (promo-code gated, no real charge yet)
# Deterministic tax math (never left to the model) + Claude-generated
# step-by-step filing instructions. Single-request flow (upload → parse →
# compute → generate → respond) — no server-side scan cache, so this
# doesn't share the multi-worker cache-loss risk other tools had.
# ═══════════════════════════════════════════════════════════

ITR_ASSISTANT_PRICE_PAISE = 49900  # Rs 499 — NOT charged yet during beta; promo code required

# Beta testers only. Swap for real Razorpay once a handful of real Form16s
# have been run through generate_itr_instructions() and manually reviewed.
ITR_BETA_PROMO_CODES = {
    "ATHARVATEST499": "Founder test access",
    "BETA499FREE": "Beta tester access",
}
ITR_PROMO_USAGE_LIMIT = 20  # hard cap per code, so a leaked code can't run up API costs indefinitely
ITR_PROMO_USAGE_COUNTS = defaultdict(int)  # in-memory; resets on redeploy, which is fine for a beta cost cap

ITR_ASSESSMENT_YEAR = "AY 2026-27"
ITR_FINANCIAL_YEAR = "FY 2025-26"

ITR_NEW_REGIME_SLABS = [
    (0, 400000, 0.00),
    (400001, 800000, 0.05),
    (800001, 1200000, 0.10),
    (1200001, 1600000, 0.15),
    (1600001, 2000000, 0.20),
    (2000001, 2400000, 0.25),
    (2400001, None, 0.30),
]
ITR_STANDARD_DEDUCTION_SALARIED = 75000
ITR_SECTION_87A_REBATE_LIMIT_INCOME = 1200000
ITR_SECTION_87A_REBATE_MAX = 60000
ITR_CESS_RATE = 0.04
ITR_BELATED_RETURN_DEADLINE = "31 December 2026"

ITR_NOTES_FOR_MODEL = """
Ground rules the assistant must follow when generating instructions:
- New regime is the DEFAULT regime for AY 2026-27; most deductions (80C, 80D, HRA exemption,
  home loan interest on self-occupied property) are NOT available under the new regime.
  Only a few are: employer's NPS contribution u/s 80CCD(2), standard deduction of Rs 75,000
  for salaried/pensioners.
- Do not invent deduction sections that don't apply to the new regime.
- Compute tax using the provided slabs on (Gross Salary - Standard Deduction - any employer NPS
  contribution under 80CCD(2)), then apply Section 87A rebate if taxable income <= 12,00,000
  (rebate capped at tax payable or Rs 60,000, whichever is lower), then add 4% cess.
- If the person missed the 31 July 2026 due date, this is now a BELATED RETURN under
  Section 139(4), filable until 31 December 2026, with Section 234F late fee and Section 234A
  monthly interest on any unpaid tax from 1 August 2026.
- Always state which ITR form applies (ITR-1 for salary + one house property + other income
  under Rs 50 lakh with no capital gains; ITR-2 if capital gains/foreign assets/multiple
  properties are involved) and flag if the case looks like it needs ITR-2 instead of ITR-1.
- Give portal navigation as literal steps a first-time filer can follow
  (e.g. "Log in at incometax.gov.in -> e-File -> Income Tax Returns -> File Income Tax Return").
- Never state a number you were not given or computed from given inputs. If a required field
  is missing from the extracted Form16 data, say exactly what's missing and stop rather than
  guessing.
"""

ITR_SYSTEM_PROMPT = f"""You are a senior Chartered Accountant preparing exact, step-by-step
filing instructions for a salaried individual filing under the NEW tax regime for
{ITR_ASSESSMENT_YEAR} ({ITR_FINANCIAL_YEAR}) on the Indian income tax e-filing portal
(incometax.gov.in). The person has already decided to use the new regime — do not
discuss or compare the old regime.

{ITR_NOTES_FOR_MODEL}

Today's date context: the original due date (31 July 2026) may have already passed for
this filer. If so, treat this as a belated return under Section 139(4), filable until
{ITR_BELATED_RETURN_DEADLINE}, and say so plainly with the applicable late fee and interest —
computed from the numbers given, never invented.

Output format (plain text, not JSON):
1. One-paragraph summary: taxable income, tax payable, which ITR form applies, and whether
   this is a belated return.
2. Numbered step-by-step portal instructions, referencing the filer's actual extracted
   numbers at each relevant step (not placeholders).
3. A short "double-check before you submit" checklist.
4. A one-line disclaimer that this is automated guidance, not a signed CA opinion, and the
   filer should verify figures against Form 26AS/AIS on the portal before submission.

Be precise and concrete. Never state a figure that wasn't provided or computed for you."""

ITR_FIELD_PATTERNS = {
    "employee_name": [
        r"Name and address of the Employee[:\s]*([A-Za-z .]{3,60})",
        r"Employee Name[:\s]*([A-Za-z .]{3,60})",
        r"Name of the Employee[:\s]*([A-Za-z .]{3,60})",
    ],
    "pan": [
        r"PAN\s+of\s+the\s+Employee\s*[:\-]?\s*([A-Z]{5}[0-9]{4}[A-Z])",
        r"PAN\s+of\s+Employee\s*[:\-]?\s*([A-Z]{5}[0-9]{4}[A-Z])",
        r"Permanent\s+Account\s+Number\s*(?:of\s+the\s+)?Employee[^A-Z0-9\n]{0,20}([A-Z]{5}[0-9]{4}[A-Z])",
        # Last resort: a PAN-shaped string appearing shortly after the word "Employee"
        r"Employee[^\n]{0,60}?([A-Z]{5}[0-9]{4}[A-Z])",
    ],
    "employer_name": [
        r"Name and address of the Employer[:\s]*([A-Za-z0-9 .,&]{3,80})",
        r"Employer Name[:\s]*([A-Za-z0-9 .,&]{3,80})",
        r"Name of the Employer[:\s]*([A-Za-z0-9 .,&]{3,80})",
    ],
    "tan": [
        r"TAN\s*(?:of the Employer|of the Deductor|Deductor)?[:\s]*([A-Z]{4}[0-9]{5}[A-Z])",
    ],
    "gross_salary": [
        # Most reliable: the "(d) Total" row that sums up all of Gross Salary's sub-items
        r"\(d\)\s*Total\s*[:\-]?\s*(?:Rs\.?|₹)?\s*([\d,]+)",
        # Next best: the primary salary figure under section 17(1), a good proxy when (d) isn't found
        r"[Ss]alary\s+as\s+per\s+provisions\s+contained\s+in\s+[Ss]ection\s*17\(1\)[^\d]{0,80}([\d,]+)",
        r"[Ss]ection\s*17\(1\)[^\d]{0,80}([\d,]+)",
        # Wider generic fallback, in case a simpler/summary-style Form16 does put the figure nearby
        r"Gross [Ss]alary[^\d]{0,150}([\d,]+)",
        r"Total Gross Salary[^\d]{0,60}([\d,]+)",
        r"Gross Total Income[^\d]{0,80}([\d,]+)",
    ],
    "hra_received": [
        r"House Rent Allowance[^\d]{0,60}([\d,]+)",
        r"HRA[^\d]{0,60}([\d,]+)",
    ],
    "standard_deduction": [
        r"Standard [Dd]eduction[^\d]{0,60}([\d,]+)",
    ],
    "section_80c": [
        r"(?:80C|Section 80C)[^\d]{0,60}([\d,]+)",
    ],
    "section_80ccd2": [
        r"80CCD\(2\)[^\d]{0,80}([\d,]+)",
    ],
    "tds_deducted": [
        r"Total [Tt]ax [Dd]educted[^\d]{0,80}([\d,]+)",
        r"Total Amount of Tax Deducted[^\d]{0,80}([\d,]+)",
        r"Total\s*[Tt]ax\s*[Dd]educted\s*at\s*[Ss]ource[^\d]{0,80}([\d,]+)",
        r"Total\s*[Tt]ax\s*[Dd]eposited[^\d]{0,80}([\d,]+)",
    ],
    "assessment_year": [
        r"Assessment Year[:\s]*([0-9]{4}-[0-9]{2})",
    ],
}
ITR_REQUIRED_FOR_FILING = ["pan", "gross_salary", "tds_deducted"]
# Below this many characters of extracted text, the PDF is almost certainly a scanned
# image (or otherwise has no real text layer) rather than a real-format issue.
ITR_SCANNED_PDF_TEXT_THRESHOLD = 200


def _itr_clean_number(raw):
    if raw is None:
        return None
    try:
        return int(str(raw).replace(",", "").strip())
    except (ValueError, TypeError):
        return None


def _itr_first_match(patterns, text):
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return match.group(1).strip()
    return None


def parse_form16_regex(pdf_path):
    """Fallback path: regex over flattened text. Kept as a backup for when the
    Claude extraction call fails (e.g. API outage) — used ONLY as a fallback,
    because pdfplumber's text flattening can scramble table column order
    (e.g. Employee PAN vs Deductor PAN sitting side by side in a table),
    which regex has no way to tell apart. See parse_form16() for the primary,
    much more reliable path."""
    text_parts = []
    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            text_parts.append(page.extract_text() or "")
    text = "\n".join(text_parts)

    likely_scanned = len(text.strip()) < ITR_SCANNED_PDF_TEXT_THRESHOLD

    extracted = {}
    for field, patterns in ITR_FIELD_PATTERNS.items():
        value = _itr_first_match(patterns, text)
        if field in ("gross_salary", "hra_received", "standard_deduction",
                     "section_80c", "section_80ccd2", "tds_deducted"):
            value = _itr_clean_number(value)
        extracted[field] = value

    missing = [f for f in ITR_REQUIRED_FOR_FILING if not extracted.get(f)]
    return extracted, missing, likely_scanned


ITR_EXTRACTION_PROMPT = """This PDF is an Indian Form 16 (TDS certificate on salary), Part A and/or Part B.
Read the actual table structure carefully — do NOT confuse the Deductor's (employer's) PAN
with the Employee's PAN, they are usually shown side by side in a table and are easy to
mix up if you don't look at which column/row each one is actually in.

Extract exactly these fields and output ONLY valid JSON, no markdown, no preamble:
{
  "employee_name": string or null,
  "pan": string or null,           // the EMPLOYEE's PAN specifically, format AAAAA9999A
  "employer_name": string or null,
  "tan": string or null,           // the Deductor's/Employer's TAN, format AAAA99999A
  "gross_salary": number or null,  // the Gross Salary total — usually row "(d) Total" under
                                    // "1. Gross Salary" in Part B, i.e. sum of 17(1)+17(2)+17(3).
                                    // If only "Salary as per section 17(1)" is present with no
                                    // separate (d) Total row, use that figure.
  "hra_received": number or null,  // House Rent Allowance amount, if shown
  "standard_deduction": number or null,
  "section_80c": number or null,
  "section_80ccd2": number or null,
  "tds_deducted": number or null,  // Total tax deducted at source (the final total, not a
                                    // single quarter's figure)
  "assessment_year": string or null  // format "2026-27"
}

Rules:
- All money fields must be plain numbers (no commas, no Rs./₹ symbol, no decimals unless present).
- If a field is genuinely not present or you are not confident, output null for it — never guess
  or estimate a value.
- Output ONLY the JSON object, nothing else."""


def parse_form16_claude(pdf_path):
    """Primary extraction path: sends the actual PDF to Claude and lets it read
    the real table structure, rather than flattening to text and regexing it
    (which loses column alignment and can e.g. return the Deductor's PAN
    instead of the Employee's PAN). Falls back to parse_form16_regex() if the
    API call itself fails for any reason (e.g. outage) — but a successful
    Claude call is always preferred as the more reliable read.

    Returns (extracted: dict, missing: list[str], likely_scanned: bool).
    """
    claude_key = os.environ.get("ANTHROPIC_API_KEY")
    if not claude_key:
        raise RuntimeError("Server not configured. Missing ANTHROPIC_API_KEY.")

    with open(pdf_path, "rb") as fh:
        pdf_b64 = base64.b64encode(fh.read()).decode("utf-8")

    payload = json.dumps({
        "model": "claude-sonnet-4-6",
        "max_tokens": 1024,
        "temperature": 0,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": pdf_b64}},
                {"type": "text", "text": ITR_EXTRACTION_PROMPT}
            ]
        }]
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "x-api-key": claude_key,
            "anthropic-version": "2023-06-01"
        },
        method="POST"
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        result = json.loads(resp.read().decode("utf-8"))

    raw_text = "".join(
        block.get("text", "") for block in result.get("content", []) if block.get("type") == "text"
    ).strip()

    # Strip accidental markdown fences, just in case
    if raw_text.startswith("```"):
        raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text.strip())

    parsed = json.loads(raw_text)

    extracted = {
        "employee_name": parsed.get("employee_name"),
        "pan": (parsed.get("pan") or "").strip().upper() or None,
        "employer_name": parsed.get("employer_name"),
        "tan": (parsed.get("tan") or "").strip().upper() or None,
        "gross_salary": _itr_clean_number(parsed.get("gross_salary")),
        "hra_received": _itr_clean_number(parsed.get("hra_received")),
        "standard_deduction": _itr_clean_number(parsed.get("standard_deduction")),
        "section_80c": _itr_clean_number(parsed.get("section_80c")),
        "section_80ccd2": _itr_clean_number(parsed.get("section_80ccd2")),
        "tds_deducted": _itr_clean_number(parsed.get("tds_deducted")),
        "assessment_year": parsed.get("assessment_year"),
    }
    # Validate PAN actually looks like a PAN — if the model returned something
    # malformed, treat it as not found rather than passing garbage downstream.
    if extracted["pan"] and not re.match(r"^[A-Z]{5}[0-9]{4}[A-Z]$", extracted["pan"]):
        extracted["pan"] = None

    missing = [f for f in ITR_REQUIRED_FOR_FILING if not extracted.get(f)]
    return extracted, missing, False  # Claude read real text, so "likely_scanned" doesn't apply


def parse_form16(pdf_path):
    """Returns (extracted: dict, missing: list[str], likely_scanned: bool).
    Tries the Claude-based extraction first (reads the actual PDF/table
    structure, most reliable). Falls back to the regex-over-text method only
    if the Claude call itself errors out (e.g. API outage) — a successful
    Claude read is always preferred."""
    try:
        return parse_form16_claude(pdf_path)
    except Exception as e:
        print(f"parse_form16_claude failed, falling back to regex: {type(e).__name__}: {e}")
        return parse_form16_regex(pdf_path)


def _itr_slab_tax(taxable_income):
    tax = 0
    for lower, upper, rate in ITR_NEW_REGIME_SLABS:
        if taxable_income <= lower:
            break
        top = upper if upper is not None else taxable_income
        span = min(taxable_income, top) - lower + (1 if lower > 0 else 0)
        if span > 0:
            tax += span * rate
    return round(tax)


def compute_new_regime_tax(gross_salary, section_80ccd2=0):
    """Deterministic computation — this number is never left to the model."""
    gross_salary = gross_salary or 0
    section_80ccd2 = section_80ccd2 or 0

    taxable_income = max(0, gross_salary - ITR_STANDARD_DEDUCTION_SALARIED - section_80ccd2)
    tax_before_rebate = _itr_slab_tax(taxable_income)

    rebate = 0
    if taxable_income <= ITR_SECTION_87A_REBATE_LIMIT_INCOME:
        rebate = min(tax_before_rebate, ITR_SECTION_87A_REBATE_MAX)

    tax_after_rebate = max(0, tax_before_rebate - rebate)
    cess = round(tax_after_rebate * ITR_CESS_RATE)
    total_tax = tax_after_rebate + cess

    return {
        "taxable_income": taxable_income,
        "tax_before_rebate": tax_before_rebate,
        "rebate_87a": rebate,
        "tax_after_rebate": tax_after_rebate,
        "cess": cess,
        "total_tax_payable": total_tax,
    }


def generate_itr_instructions(extracted, tax_result, missed_deadline):
    claude_key = os.environ.get("ANTHROPIC_API_KEY")
    if not claude_key:
        raise RuntimeError("Server not configured. Missing ANTHROPIC_API_KEY.")

    user_payload = {
        "form16_extracted": extracted,
        "computed_tax": tax_result,
        "missed_july_31_deadline": missed_deadline,
    }
    user_content = ("Here is the filer's extracted Form16 data and pre-computed tax figures. "
                    "Generate the filing instructions per the system prompt.\n\n" +
                    json.dumps(user_payload, indent=2))

    payload = json.dumps({
        "model": "claude-sonnet-4-6",
        "max_tokens": 3000,
        "system": ITR_SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": user_content}]
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "x-api-key": claude_key,
            "anthropic-version": "2023-06-01"
        },
        method="POST"
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        result = json.loads(resp.read().decode("utf-8"))

    return "".join(
        block.get("text", "") for block in result.get("content", []) if block.get("type") == "text"
    ).strip()


@app.route('/api/create-itr-order', methods=['POST', 'OPTIONS'])
def create_itr_order():
    """Matches the existing create_subscription_scan_order() pattern exactly."""
    if request.method == "OPTIONS":
        return "", 200
    try:
        order = rzp.order.create({
            "amount": ITR_ASSISTANT_PRICE_PAISE,
            "currency": "INR",
            "receipt": f"itr_{os.urandom(4).hex()}",
        })
        return jsonify({
            "order_id": order["id"],
            "amount": order["amount"],
            "currency": order["currency"],
            "razorpay_key": os.environ.get("RAZORPAY_KEY_ID")
        })
    except Exception as e:
        print(f"create-itr-order error: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/itr-analyze", methods=["POST", "OPTIONS"])
def itr_analyze():
    if request.method == "OPTIONS":
        return "", 200

    promo_code = (request.form.get("promo_code") or "").strip().upper()
    razorpay_order_id = request.form.get("razorpay_order_id")
    razorpay_payment_id = request.form.get("razorpay_payment_id")
    razorpay_signature = request.form.get("razorpay_signature")

    access_granted = False

    if promo_code and promo_code in ITR_BETA_PROMO_CODES:
        if ITR_PROMO_USAGE_COUNTS[promo_code] >= ITR_PROMO_USAGE_LIMIT:
            return jsonify({
                "success": False,
                "error": "This invite code has hit its beta usage limit. Please pay to "
                         "unlock, or ask for a fresh invite code."
            }), 403
        access_granted = True
    elif razorpay_order_id and razorpay_payment_id and razorpay_signature:
        body = f"{razorpay_order_id}|{razorpay_payment_id}"
        expected_signature = hmac.new(
            os.environ.get("RAZORPAY_KEY_SECRET", "").encode(),
            body.encode(),
            hashlib.sha256
        ).hexdigest()
        if expected_signature == razorpay_signature:
            access_granted = True
        else:
            return jsonify({
                "success": False,
                "error": "Payment verification failed. If you were charged, please contact "
                         "support with your payment ID — you have not lost your money."
            }), 400

    if not access_granted:
        return jsonify({
            "success": False,
            "error": "Please pay to unlock your ITR filing instructions, or enter a valid "
                     "invite code."
        }), 403

    missed_deadline = request.form.get("missed_deadline") == "yes"
    form16 = request.files.get("form16")
    if not form16 or form16.filename == "":
        return jsonify({"success": False, "error": "Please upload your Form16 PDF."}), 400


    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as tmp:
            form16.save(tmp.name)
            tmp_path = tmp.name

        extracted, missing, likely_scanned = parse_form16(tmp_path)
        if missing:
            if likely_scanned:
                error_msg = (
                    "We couldn't read any text from this PDF at all — it looks like a "
                    "scanned copy or photo saved as a PDF rather than a text-based PDF. "
                    "Please re-download your Form16 directly from your employer's payroll "
                    "portal or TRACES as a PDF (not a scan/photo) and try again."
                )
            else:
                error_msg = (
                    f"We could read your Form16, but couldn't confidently find these "
                    f"required fields: {', '.join(missing)}. Your Form16's layout may "
                    f"differ from what we recognise. Please double check the PDF isn't "
                    f"password-protected or a scanned copy, and try again — if it still "
                    f"fails, contact support and we'll take a look at this specific format."
                )
            return jsonify({"success": False, "error": error_msg}), 200

        tax_result = compute_new_regime_tax(
            gross_salary=extracted.get("gross_salary"),
            section_80ccd2=extracted.get("section_80ccd2") or 0,
        )

        try:
            instructions = generate_itr_instructions(extracted, tax_result, missed_deadline)
        except Exception as e:
            print(f"itr-analyze instruction generation error: {type(e).__name__}: {e}")
            return jsonify({
                "success": False,
                "error": "Your Form16 was read and your tax was computed correctly, but the "
                         "step-by-step instructions could not be generated right now. Please "
                         "try again in a moment."
            }), 200

        if promo_code and promo_code in ITR_BETA_PROMO_CODES:
            ITR_PROMO_USAGE_COUNTS[promo_code] += 1

        return jsonify({
            "success": True,
            "extracted": extracted,
            "tax_result": tax_result,
            "instructions": instructions,
        })
    except Exception as e:
        print(f"itr-analyze error: {type(e).__name__}: {e}")
        return jsonify({"success": False, "error": "Could not process this Form16. Please try again."}), 200
    finally:
        # Never retain uploaded PAN/salary data on disk
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)


@app.route("/", methods=["GET"])
def health():
    return jsonify({"status": "ok", "service": "SalaryBit API"})


# ── BREAKOUT SCANNER (Binance spot) ──────────────────────────
# Pure client-side tool — it calls Binance's public market-data API directly
# from the browser, no server-side computation or Claude call involved.
# This route only gates access: pay for a 10-scan pack (or use the promo
# bypass code), then the frontend runs scans itself and tracks the credit
# count locally (no login system on this site, so credits live in the
# browser via localStorage — same "no account needed" pattern as every
# other tool here). INR only for now.
BREAKOUT_SCANNER_SCANS_PER_PACK = 10
BREAKOUT_SCANNER_PRICE_INR_PAISE = 9900   # Rs 99 for 10 scans


@app.route("/api/create-breakoutscanner-order", methods=["POST", "OPTIONS"])
def create_breakoutscanner_order():
    if request.method == "OPTIONS":
        return "", 200
    try:
        order = rzp.order.create({
            "amount": BREAKOUT_SCANNER_PRICE_INR_PAISE,
            "currency": "INR",
            "receipt": f"breakoutscanner_{os.urandom(4).hex()}",
        })
        return jsonify({
            "order_id": order["id"],
            "amount": order["amount"],
            "currency": order["currency"],
            "razorpay_key": os.environ.get("RAZORPAY_KEY_ID"),
            "scans_granted": BREAKOUT_SCANNER_SCANS_PER_PACK
        })
    except Exception as e:
        print(f"create-breakoutscanner-order error: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/verify-breakoutscanner-payment", methods=["POST", "OPTIONS"])
def verify_breakoutscanner_payment():
    """Verifies payment (or a promo bypass code), then just returns success —
    the actual scan runs entirely client-side against Binance, nothing to
    generate server-side. Credit tracking (10 scans per pack) happens in
    the browser, not here."""
    if request.method == "OPTIONS":
        return "", 200
    data = request.get_json(silent=True) or {}

    promo_code = (data.get("promo_code") or "").strip()

    if promo_code and promo_code == PROMO_BYPASS_CODE:
        payment_id = f"promo_{os.urandom(4).hex()}"
        print(f"[breakoutscanner] PROMO bypass unlock | code used")
        return jsonify({"success": True, "payment_id": payment_id, "scans_granted": BREAKOUT_SCANNER_SCANS_PER_PACK})

    order_id = data.get("razorpay_order_id")
    payment_id = data.get("razorpay_payment_id")
    signature = data.get("razorpay_signature")

    if not all([order_id, payment_id, signature]):
        return jsonify({"success": False, "error": "Missing required fields."}), 400

    body = f"{order_id}|{payment_id}"
    expected = hmac.new(
        os.environ.get("RAZORPAY_KEY_SECRET", "").encode(),
        body.encode(),
        hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(str(expected), str(signature)):
        return jsonify({"success": False, "error": "Payment verification failed."}), 400

    print(f"[breakoutscanner] paid unlock | payment_id={payment_id}")
    return jsonify({"success": True, "payment_id": payment_id, "scans_granted": BREAKOUT_SCANNER_SCANS_PER_PACK})


# =========================================================================
# Superannuation Fund Exit Report — paid add-on for superannuation-navigator.html
# =========================================================================
SUPERANNUATION_REPORT_PRICE_PAISE = 9900  # Rs 99


def compute_superannuation_exit_numbers(corpus_estimate, tax_slab_percent, new_employer_offers_scheme):
    """Pure deterministic math — no AI involved in the numbers themselves,
    same principle as the rest of the codebase: Claude narrates, it never
    computes the figures."""
    corpus_estimate = max(0, corpus_estimate or 0)
    tax_slab_percent = max(0, min(42, tax_slab_percent or 30))  # sane bounds incl. surcharge+cess bands

    tax_if_withdrawn_now = round(corpus_estimate * (tax_slab_percent / 100))
    net_if_withdrawn_now = corpus_estimate - tax_if_withdrawn_now
    value_preserved_if_deferred = corpus_estimate  # stays intact, tax-deferred, continues compounding

    return {
        "corpus_estimate": corpus_estimate,
        "tax_slab_percent": tax_slab_percent,
        "tax_if_withdrawn_now": tax_if_withdrawn_now,
        "net_if_withdrawn_now": net_if_withdrawn_now,
        "value_preserved_if_deferred": value_preserved_if_deferred,
        "immediate_tax_cost_of_withdrawing": tax_if_withdrawn_now,
        "new_employer_offers_scheme": bool(new_employer_offers_scheme),
    }


SUPERANNUATION_SYSTEM_PROMPT = """You are a calm, precise Indian personal-finance writer for SalaryBit,
generating a short personalized action report about someone's superannuation fund as they leave a job.

You will be given: their situation (resignation/retirement/death-disability), whether they have gratuity,
whether their fund is approved, a rough corpus estimate, their tax slab, whether their new employer offers
a superannuation scheme, and pre-computed numbers (tax cost if withdrawn now vs value preserved if deferred/
transferred). NEVER recompute or alter the numbers you're given — only narrate and explain them.

Output ONLY valid JSON, no markdown fences, no preamble, in exactly this shape:
{
  "headline": "A short, specific 6-10 word verdict, e.g. 'Transfer beats withdrawing by Rs 1,80,000'",
  "verdict_paragraph": "One tight paragraph (3-4 sentences) stating plainly what their best move is and why, using their actual numbers.",
  "next_steps": [
    "Concrete step 1 — what to ask HR, a specific document/form to request, etc.",
    "Concrete step 2",
    "... 4-6 steps total, each one specific and actionable"
  ],
  "hr_message": "A ready-to-send message they could copy and send to HR/payroll, in quotes, professional tone, referencing their specific situation.",
  "hidden_benefit_paragraph": "One paragraph on how their employer's superannuation contribution was invisible in their taxable salary (up to the combined Rs 7.5 lakh/year cap across EPF+NPS+superannuation under Section 17(2)), unlike an equivalent cash bonus which would be fully taxed — framed around their specific numbers.",
  "disclaimer": "One line: this is a general guide, not personalised tax/legal advice, confirm with HR/trust deed/CA before acting."
}

Do not invent scheme-specific rules; when uncertain, say to confirm with HR/the trust deed rather than
asserting a fact you don't have. Keep total content tight — this is a report someone paid for and will
read in under two minutes."""


def generate_superannuation_report(inputs, numbers):
    claude_key = os.environ.get("ANTHROPIC_API_KEY")
    if not claude_key:
        raise RuntimeError("Server not configured. Missing ANTHROPIC_API_KEY.")

    user_payload = {"inputs": inputs, "computed_numbers": numbers}
    payload = json.dumps({
        "model": "claude-sonnet-4-6",
        "max_tokens": 900,
        "temperature": 0.3,
        "system": SUPERANNUATION_SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)}]
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "x-api-key": claude_key,
            "anthropic-version": "2023-06-01"
        },
        method="POST"
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        result = json.loads(resp.read().decode("utf-8"))

    raw_text = "".join(
        block.get("text", "") for block in result.get("content", []) if block.get("type") == "text"
    ).strip()

    if raw_text.startswith("```"):
        raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text.strip())

    try:
        parsed = json.loads(raw_text)
        return {
            "headline": parsed.get("headline") or "Your Personalized Action Plan",
            "verdict_paragraph": parsed.get("verdict_paragraph") or "",
            "next_steps": parsed.get("next_steps") or [],
            "hr_message": parsed.get("hr_message") or "",
            "hidden_benefit_paragraph": parsed.get("hidden_benefit_paragraph") or "",
            "disclaimer": parsed.get("disclaimer") or
                "This is a general guide, not personalised tax or legal advice — confirm exact "
                "figures with your HR team, the fund's trust deed, or a CA before acting.",
        }
    except (json.JSONDecodeError, AttributeError):
        # Fallback: Claude didn't return clean JSON. Don't fail the paid request —
        # show the raw text in a single block rather than losing the report entirely.
        return {
            "headline": "Your Personalized Action Plan",
            "verdict_paragraph": raw_text,
            "next_steps": [],
            "hr_message": "",
            "hidden_benefit_paragraph": "",
            "disclaimer": "This is a general guide, not personalised tax or legal advice — confirm "
                          "exact figures with your HR team, the fund's trust deed, or a CA before acting.",
        }


@app.route('/api/create-superannuation-order', methods=['POST', 'OPTIONS'])
def create_superannuation_order():
    if request.method == "OPTIONS":
        return "", 200
    try:
        order = rzp.order.create({
            "amount": SUPERANNUATION_REPORT_PRICE_PAISE,
            "currency": "INR",
            "receipt": f"super_{os.urandom(4).hex()}",
        })
        return jsonify({
            "order_id": order["id"],
            "amount": order["amount"],
            "currency": order["currency"],
            "razorpay_key": os.environ.get("RAZORPAY_KEY_ID")
        })
    except Exception as e:
        print(f"create-superannuation-order error: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/superannuation-report", methods=["POST", "OPTIONS"])
def superannuation_report():
    if request.method == "OPTIONS":
        return "", 200

    data = request.get_json(silent=True) or {}

    promo_code = (data.get("promo_code") or "").strip().upper()
    razorpay_order_id = data.get("razorpay_order_id")
    razorpay_payment_id = data.get("razorpay_payment_id")
    razorpay_signature = data.get("razorpay_signature")

    access_granted = False

    if promo_code and promo_code in ITR_BETA_PROMO_CODES:
        if ITR_PROMO_USAGE_COUNTS[promo_code] >= ITR_PROMO_USAGE_LIMIT:
            return jsonify({"success": False, "error": "This promo code has hit its testing usage cap."}), 403
        ITR_PROMO_USAGE_COUNTS[promo_code] += 1
        access_granted = True
    elif razorpay_order_id and razorpay_payment_id and razorpay_signature:
        body = f"{razorpay_order_id}|{razorpay_payment_id}"
        expected_signature = hmac.new(
            os.environ.get("RAZORPAY_KEY_SECRET", "").encode(),
            body.encode(),
            hashlib.sha256
        ).hexdigest()
        if expected_signature == razorpay_signature:
            access_granted = True
        else:
            return jsonify({
                "success": False,
                "error": "Payment verification failed. If you were charged, please contact "
                         "support with your payment ID — you have not lost your money."
            }), 400

    if not access_granted:
        return jsonify({"success": False, "error": "Payment or a valid promo code is required."}), 403

    try:
        corpus_estimate = float(data.get("corpus_estimate") or 0)
        tax_slab_percent = float(data.get("tax_slab_percent") or 30)
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Please enter valid numbers."}), 400

    inputs = {
        "reason": data.get("reason"),
        "gratuity": data.get("gratuity"),
        "approved": data.get("approved"),
        "new_employer_offers_scheme": data.get("new_employer_offers_scheme"),
    }
    numbers = compute_superannuation_exit_numbers(
        corpus_estimate, tax_slab_percent, data.get("new_employer_offers_scheme")
    )

    try:
        report_text = generate_superannuation_report(inputs, numbers)
    except Exception as e:
        print(f"generate_superannuation_report error: {e}")
        return jsonify({
            "success": False,
            "error": "Could not generate your report right now. Please try again in a moment — "
                     "you have already been charged, so contact support if this keeps failing."
        }), 500

    return jsonify({"success": True, "numbers": numbers, "report": report_text}), 200


@app.route('/api/superannuation-report-pdf', methods=['POST', 'OPTIONS'])
def superannuation_report_pdf():
    """Regenerates the paid Superannuation report as a downloadable, branded PDF.
    Requires the already-generated report + numbers JSON to be POSTed back —
    no server-side payment re-check here, same trust boundary as
    payslip_report_pdf() (this only runs after superannuation_report() has
    already handed the report to the browser)."""
    if request.method == "OPTIONS":
        return "", 200
    data = request.get_json(silent=True) or {}
    report = data.get("report")
    numbers = data.get("numbers") or {}
    if not report:
        return jsonify({"error": "No report data provided."}), 400

    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib.units import mm
        from reportlab.lib import colors as rl_colors
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
        from reportlab.platypus.flowables import HRFlowable
    except ImportError:
        return jsonify({"error": "PDF generation not available on the server."}), 500

    # Matches this tool's own on-page palette (--navy, --green, --amber)
    NAVY = rl_colors.HexColor("#1f3a5f")
    GREEN = rl_colors.HexColor("#2f6f5e")
    AMBER = rl_colors.HexColor("#b8752c")
    INK = rl_colors.HexColor("#1c2430")
    MUTED = rl_colors.HexColor("#6b6458")
    LINE = rl_colors.HexColor("#e2ddd0")

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, topMargin=16 * mm, bottomMargin=20 * mm,
                             leftMargin=18 * mm, rightMargin=18 * mm)
    styles = getSampleStyleSheet()
    brand_style = ParagraphStyle("BrandX", parent=styles["Normal"], fontSize=11, fontName="Helvetica-Bold",
                                  textColor=NAVY, spaceAfter=2)
    title_style = ParagraphStyle("TitleX", parent=styles["Title"], fontSize=19,
                                  textColor=INK, spaceBefore=0, spaceAfter=2)
    meta_style = ParagraphStyle("MetaX", parent=styles["BodyText"], fontSize=9, textColor=MUTED)
    h2 = ParagraphStyle("H2X", parent=styles["Heading2"], fontSize=13, textColor=NAVY,
                         spaceBefore=16, spaceAfter=4)
    body = ParagraphStyle("BodyX", parent=styles["BodyText"], fontSize=10.5, leading=15)
    small = ParagraphStyle("Small", parent=styles["BodyText"], fontSize=8.5, textColor=MUTED)
    headline_style = ParagraphStyle("HeadlineX", parent=styles["BodyText"], fontSize=13, fontName="Helvetica-Bold",
                                     textColor=INK, leading=17)
    disclaimer_style = ParagraphStyle("DisclaimerX", parent=styles["BodyText"], fontSize=8, textColor=MUTED, leading=11)

    report_id = f"SB-SUP-{datetime.now().strftime('%Y%m%d')}-{os.urandom(3).hex().upper()}"

    story = [
        Paragraph("SALARYBIT", brand_style),
        Paragraph("Superannuation Fund — Personalized Exit Report", title_style),
        HRFlowable(width="100%", thickness=1.4, color=NAVY, spaceAfter=6),
        Paragraph(
            f"Report ID: {report_id} &nbsp;&nbsp;|&nbsp;&nbsp; "
            f"Generated: {datetime.now().strftime('%d %b %Y, %I:%M %p')} IST &nbsp;&nbsp;|&nbsp;&nbsp; "
            f"AI-Assisted Personal Finance Guidance",
            meta_style
        ),
        Spacer(1, 6 * mm),
    ]

    headline = report.get("headline")
    if headline:
        story.append(Table(
            [[Paragraph(headline, headline_style)]],
            colWidths=[doc.width],
            style=TableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), rl_colors.HexColor("#eaf2ee")),
                ("BOX", (0, 0), (-1, -1), 0.75, GREEN),
                ("LEFTPADDING", (0, 0), (-1, -1), 14),
                ("RIGHTPADDING", (0, 0), (-1, -1), 14),
                ("TOPPADDING", (0, 0), (-1, -1), 10),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
            ])
        ))
        story.append(Spacer(1, 6 * mm))

    section_num = [0]
    def numbered_h2(text):
        section_num[0] += 1
        return Paragraph(f"{section_num[0]}. {text}", h2)

    if report.get("verdict_paragraph"):
        story.append(numbered_h2("What You Should Do"))
        story.append(Paragraph(report["verdict_paragraph"], body))

    if numbers:
        story.append(numbered_h2("Your Numbers"))
        rows = [["", "Amount"]]
        if numbers.get("corpus_estimate") is not None:
            rows.append(["Estimated Corpus", f"Rs {numbers['corpus_estimate']:,.0f}"])
        if numbers.get("tax_slab_percent") is not None:
            rows.append(["Your Tax Slab", f"{numbers['tax_slab_percent']:.0f}%"])
        if numbers.get("tax_if_withdrawn_now") is not None:
            rows.append(["Tax Cost If Withdrawn Now", f"Rs {numbers['tax_if_withdrawn_now']:,.0f}"])
        if numbers.get("net_if_withdrawn_now") is not None:
            rows.append(["Net In Hand If Withdrawn", f"Rs {numbers['net_if_withdrawn_now']:,.0f}"])
        if numbers.get("value_preserved_if_deferred") is not None:
            rows.append(["Value Preserved If Transferred", f"Rs {numbers['value_preserved_if_deferred']:,.0f}"])
        if len(rows) > 1:
            t = Table(rows, colWidths=[doc.width * 0.6, doc.width * 0.4], hAlign="LEFT")
            t.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), NAVY),
                ("TEXTCOLOR", (0, 0), (-1, 0), rl_colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, -1), 9.5),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [rl_colors.white, rl_colors.HexColor("#f7f5f0")]),
                ("GRID", (0, 0), (-1, -1), 0.5, LINE),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
            ]))
            story.append(t)

    next_steps = report.get("next_steps") or []
    if next_steps:
        story.append(numbered_h2("Concrete Next Steps"))
        for i, step in enumerate(next_steps, 1):
            story.append(Paragraph(f"{i}. {step}", body))

    if report.get("hr_message"):
        story.append(numbered_h2("Ready-to-Send Message for HR"))
        story.append(Table(
            [[Paragraph(f'"{report["hr_message"]}"', ParagraphStyle(
                "HRMsg", parent=body, fontName="Helvetica-Oblique"))]],
            colWidths=[doc.width],
            style=TableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), rl_colors.HexColor("#f7f5f0")),
                ("BOX", (0, 0), (-1, -1), 0.5, LINE),
                ("LEFTPADDING", (0, 0), (-1, -1), 12),
                ("RIGHTPADDING", (0, 0), (-1, -1), 12),
                ("TOPPADDING", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
            ])
        ))

    if report.get("hidden_benefit_paragraph"):
        story.append(numbered_h2("Why This Matters — The Hidden Benefit"))
        story.append(Paragraph(report["hidden_benefit_paragraph"], body))

    story.append(Spacer(1, 8 * mm))
    story.append(HRFlowable(width="100%", thickness=0.6, color=LINE, spaceAfter=6))
    disclaimer_text = report.get("disclaimer") or (
        "This is a general guide, not personalised tax or legal advice — confirm exact figures "
        "with your HR team, the fund's trust deed, or a CA before acting."
    )
    story.append(Paragraph(
        f"<b>Disclaimer:</b> {disclaimer_text} Report generated by SalaryBit.in on "
        f"{datetime.now().strftime('%d %b %Y')}.",
        disclaimer_style))

    doc.build(story)
    buf.seek(0)
    filename = f"salarybit-superannuation-report-{datetime.now().strftime('%Y%m%d')}.pdf"
    return Response(
        buf.read(), mimetype="application/pdf",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )




# =========================================================================
# Debit Card Accident Claim Kit — paid add-on for
# tools/accident-cover-checker.html
# =========================================================================
CLAIM_KIT_PRICE_PAISE = 9900  # Rs 99

CLAIM_KIT_SYSTEM_PROMPT = """You are a calm, precise Indian consumer-rights writer for SalaryBit,
drafting a set of personalized letters for someone claiming personal accident insurance cover
bundled with a debit card, usually after the death or disabling injury of a family member.

The person filling this in may be in emotional distress. Keep every letter formal, factual, and
free of legal jargon they'd have to decode. NEVER invent facts you weren't given — leave a bracketed
placeholder like [Reference Number] if information wasn't supplied, rather than guessing.

You will be given: bank name, card variant, cardholder's full name, claimant's full name and their
relationship to the cardholder, date of the accident, nature of the incident (death or permanent
disability), branch/city, and optionally a claim reference number and what the bank's response was
(no response yet / rejected / partial rejection).

Output ONLY valid JSON, no markdown fences, no preamble, in exactly this shape:
{
  "claim_intimation_letter": "Full formal letter text, ready to send as-is, using the actual details given. Include a subject line, salutation, body, and a closing with placeholder lines for [Your Contact Number] and [Date] since those aren't provided.",
  "rejection_challenge_letter": "Full formal letter text challenging a rejection or a 'this card is not covered' response, referencing the actual bank/card/claim details given. If no rejection was mentioned, still generate this letter as a template to use if needed, phrased conditionally.",
  "escalation_letter": "Full formal letter text escalating to the bank's Principal Nodal Officer, referencing the actual claim reference number and dates given, and mentioning intent to approach the RBI Banking Ombudsman via cms.rbi.org.in if unresolved within 7 working days.",
  "summary_note": "A short (2-3 sentence) plain-language note to the claimant on what to do next given their specific situation — e.g. if they said the bank already rejected the claim, prioritize the rejection_challenge_letter; if no response yet, prioritize the intimation letter.",
  "disclaimer": "One line: these are drafting aids based on general banking practice, not legal advice — confirm specific requirements with the bank or a consumer rights advisor."
}

Keep tone dignified and firm, never aggressive. This is being generated for someone who may be
grieving — precision and calm authority matter more than length."""


def generate_claim_kit_letters(inputs):
    claude_key = os.environ.get("ANTHROPIC_API_KEY")
    if not claude_key:
        raise RuntimeError("Server not configured. Missing ANTHROPIC_API_KEY.")

    payload = json.dumps({
        "model": "claude-sonnet-4-6",
        "max_tokens": 2200,
        "temperature": 0.3,
        "system": CLAIM_KIT_SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": json.dumps(inputs, ensure_ascii=False)}]
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "x-api-key": claude_key,
            "anthropic-version": "2023-06-01"
        },
        method="POST"
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        result = json.loads(resp.read().decode("utf-8"))

    raw_text = "".join(
        block.get("text", "") for block in result.get("content", []) if block.get("type") == "text"
    ).strip()

    if raw_text.startswith("```"):
        raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text.strip())

    try:
        parsed = json.loads(raw_text)
        return {
            "claim_intimation_letter": parsed.get("claim_intimation_letter") or "",
            "rejection_challenge_letter": parsed.get("rejection_challenge_letter") or "",
            "escalation_letter": parsed.get("escalation_letter") or "",
            "summary_note": parsed.get("summary_note") or "",
            "disclaimer": parsed.get("disclaimer") or
                "These are drafting aids based on general banking practice, not legal advice — "
                "confirm specific requirements with the bank or a consumer rights advisor.",
        }
    except (json.JSONDecodeError, AttributeError):
        return {
            "claim_intimation_letter": raw_text,
            "rejection_challenge_letter": "",
            "escalation_letter": "",
            "summary_note": "",
            "disclaimer": "These are drafting aids based on general banking practice, not legal "
                          "advice — confirm specific requirements with the bank or a consumer "
                          "rights advisor.",
        }


@app.route('/api/create-claim-kit-order', methods=['POST', 'OPTIONS'])
def create_claim_kit_order():
    if request.method == "OPTIONS":
        return "", 200
    try:
        order = rzp.order.create({
            "amount": CLAIM_KIT_PRICE_PAISE,
            "currency": "INR",
            "receipt": f"claimkit_{os.urandom(4).hex()}",
        })
        return jsonify({
            "order_id": order["id"],
            "amount": order["amount"],
            "currency": order["currency"],
            "razorpay_key": os.environ.get("RAZORPAY_KEY_ID")
        })
    except Exception as e:
        print(f"create-claim-kit-order error: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/claim-kit-generate", methods=["POST", "OPTIONS"])
def claim_kit_generate():
    if request.method == "OPTIONS":
        return "", 200

    data = request.get_json(silent=True) or {}

    razorpay_order_id = data.get("razorpay_order_id")
    razorpay_payment_id = data.get("razorpay_payment_id")
    razorpay_signature = data.get("razorpay_signature")

    if not (razorpay_order_id and razorpay_payment_id and razorpay_signature):
        return jsonify({"success": False, "error": "Payment is required."}), 403

    body = f"{razorpay_order_id}|{razorpay_payment_id}"
    expected_signature = hmac.new(
        os.environ.get("RAZORPAY_KEY_SECRET", "").encode(),
        body.encode(),
        hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(str(expected_signature), str(razorpay_signature)):
        return jsonify({
            "success": False,
            "error": "Payment verification failed. If you were charged, please contact "
                     "support with your payment ID — you have not lost your money."
        }), 400

    inputs = {
        "bank_name": (data.get("bank_name") or "").strip(),
        "card_variant": (data.get("card_variant") or "").strip(),
        "cardholder_name": (data.get("cardholder_name") or "").strip(),
        "claimant_name": (data.get("claimant_name") or "").strip(),
        "relationship_to_cardholder": (data.get("relationship_to_cardholder") or "").strip(),
        "accident_date": (data.get("accident_date") or "").strip(),
        "incident_nature": (data.get("incident_nature") or "").strip(),  # death / permanent disability
        "branch_or_city": (data.get("branch_or_city") or "").strip(),
        "claim_reference_number": (data.get("claim_reference_number") or "").strip(),
        "bank_response_so_far": (data.get("bank_response_so_far") or "").strip(),  # no response / rejected / partial
    }

    if not inputs["cardholder_name"] or not inputs["claimant_name"] or not inputs["bank_name"]:
        return jsonify({
            "success": False,
            "error": "Please fill in at least the bank name, cardholder name, and claimant name."
        }), 400

    try:
        letters = generate_claim_kit_letters(inputs)
    except Exception as e:
        print(f"generate_claim_kit_letters error: {e}")
        return jsonify({
            "success": False,
            "error": "Could not generate your letters right now. Please try again in a moment — "
                     "you have already been charged, so contact support if this keeps failing."
        }), 500

    return jsonify({"success": True, "inputs": inputs, "letters": letters}), 200


@app.route('/api/claim-kit-pdf', methods=['POST', 'OPTIONS'])
def claim_kit_pdf():
    """Regenerates the paid Debit Card Accident Claim Kit letters as a downloadable,
    branded PDF. Requires the already-generated letters + inputs JSON to be POSTed
    back — no server-side payment re-check here, same trust boundary as
    superannuation_report_pdf() (this only runs after claim_kit_generate() has
    already handed the letters to the browser)."""
    if request.method == "OPTIONS":
        return "", 200
    data = request.get_json(silent=True) or {}
    letters = data.get("letters") or {}
    inputs = data.get("inputs") or {}
    if not letters:
        return jsonify({"error": "No letter data provided."}), 400

    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib.units import mm
        from reportlab.lib import colors as rl_colors
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak
        from reportlab.platypus.flowables import HRFlowable
    except ImportError:
        return jsonify({"error": "PDF generation not available on the server."}), 500

    NAVY = rl_colors.HexColor("#1a1a2e")
    ACCENT = rl_colors.HexColor("#5b6af0")
    INK = rl_colors.HexColor("#1a1a2e")
    MUTED = rl_colors.HexColor("#7b7b9d")
    LINE = rl_colors.HexColor("#e2e2f0")

    # Register a proper serif family (Lora) for a readable, letter-quality look
    # instead of the default bare-bones Helvetica. Guarded so repeated calls
    # within the same worker process don't re-read the files each time.
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    if "Lora" not in pdfmetrics.getRegisteredFontNames():
        font_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")
        pdfmetrics.registerFont(TTFont("Lora", os.path.join(font_dir, "Lora-Regular.ttf")))
        pdfmetrics.registerFont(TTFont("Lora-Bold", os.path.join(font_dir, "Lora-Bold.ttf")))
        pdfmetrics.registerFont(TTFont("Lora-Italic", os.path.join(font_dir, "Lora-Italic.ttf")))
        pdfmetrics.registerFont(TTFont("Lora-BoldItalic", os.path.join(font_dir, "Lora-BoldItalic.ttf")))
        pdfmetrics.registerFontFamily("Lora", normal="Lora", bold="Lora-Bold",
                                       italic="Lora-Italic", boldItalic="Lora-BoldItalic")

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, topMargin=16 * mm, bottomMargin=20 * mm,
                             leftMargin=18 * mm, rightMargin=18 * mm)
    styles = getSampleStyleSheet()
    brand_style = ParagraphStyle("BrandX", parent=styles["Normal"], fontSize=11, fontName="Lora-Bold",
                                  textColor=NAVY, spaceAfter=2)
    title_style = ParagraphStyle("TitleX", parent=styles["Title"], fontSize=17, fontName="Lora-Bold",
                                  textColor=INK, spaceBefore=0, spaceAfter=2)
    meta_style = ParagraphStyle("MetaX", parent=styles["BodyText"], fontSize=9, fontName="Lora", textColor=MUTED)
    h2 = ParagraphStyle("H2X", parent=styles["Heading2"], fontSize=13, fontName="Lora-Bold", textColor=ACCENT,
                         spaceBefore=10, spaceAfter=6)
    body = ParagraphStyle("BodyX", parent=styles["BodyText"], fontSize=10.5, fontName="Lora", leading=16.5)
    small = ParagraphStyle("Small", parent=styles["BodyText"], fontSize=8.5, fontName="Lora", textColor=MUTED)
    disclaimer_style = ParagraphStyle("DisclaimerX", parent=styles["BodyText"], fontSize=8, fontName="Lora-Italic",
                                       textColor=MUTED, leading=11)

    report_id = f"SB-CLM-{datetime.now().strftime('%Y%m%d')}-{os.urandom(3).hex().upper()}"

    def letter_paragraphs(text):
        """Preserve blank-line breaks between paragraphs/salutation/signoff."""
        return [Paragraph(p.replace("\n", "<br/>"), body) for p in text.split("\n\n") if p.strip()]

    story = [
        Paragraph("SALARYBIT", brand_style),
        Paragraph("Accident Claim Kit — Personalized Letters", title_style),
        HRFlowable(width="100%", thickness=1.4, color=NAVY, spaceAfter=6),
        Paragraph(
            f"Report ID: {report_id} &nbsp;&nbsp;|&nbsp;&nbsp; "
            f"Generated: {datetime.now().strftime('%d %b %Y, %I:%M %p')} IST &nbsp;&nbsp;|&nbsp;&nbsp; "
            f"AI-Drafted, Not Legal Advice",
            meta_style
        ),
        Spacer(1, 4 * mm),
    ]

    if inputs:
        rows = [["Field", "Detail"]]
        field_labels = [
            ("bank_name", "Bank"), ("card_variant", "Card Variant"),
            ("cardholder_name", "Cardholder"), ("claimant_name", "Claimant"),
            ("relationship_to_cardholder", "Relationship"), ("accident_date", "Accident Date"),
            ("incident_nature", "Nature"), ("branch_or_city", "Branch/City"),
            ("claim_reference_number", "Claim Ref No."), ("bank_response_so_far", "Bank's Response So Far"),
        ]
        for key, label in field_labels:
            if inputs.get(key):
                rows.append([label, inputs[key]])
        if len(rows) > 1:
            t = Table(rows, colWidths=[doc.width * 0.35, doc.width * 0.65], hAlign="LEFT")
            t.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), NAVY),
                ("TEXTCOLOR", (0, 0), (-1, 0), rl_colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Lora-Bold"),
                ("FONTNAME", (0, 1), (-1, -1), "Lora"),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [rl_colors.white, rl_colors.HexColor("#f7f7fc")]),
                ("GRID", (0, 0), (-1, -1), 0.5, LINE),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
            ]))
            story.append(t)
            story.append(Spacer(1, 6 * mm))

    if letters.get("summary_note"):
        story.append(Table(
            [[Paragraph(letters["summary_note"], body)]],
            colWidths=[doc.width],
            style=TableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), rl_colors.HexColor("#eeeef6")),
                ("BOX", (0, 0), (-1, -1), 0.75, ACCENT),
                ("LEFTPADDING", (0, 0), (-1, -1), 12),
                ("RIGHTPADDING", (0, 0), (-1, -1), 12),
                ("TOPPADDING", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
            ])
        ))
        story.append(Spacer(1, 6 * mm))

    letter_sections = [
        ("claim_intimation_letter", "1. Claim Intimation Letter — Send This First"),
        ("rejection_challenge_letter", "2. If the Bank Rejects or Denies Coverage"),
        ("escalation_letter", "3. Escalation to Principal Nodal Officer"),
    ]
    for i, (key, heading) in enumerate(letter_sections):
        if letters.get(key):
            if i > 0:
                story.append(PageBreak())
            story.append(Paragraph(heading, h2))
            story.extend(letter_paragraphs(letters[key]))

    story.append(Spacer(1, 8 * mm))
    story.append(HRFlowable(width="100%", thickness=0.6, color=LINE, spaceAfter=6))
    disclaimer_text = letters.get("disclaimer") or (
        "These are drafting aids based on general banking practice, not legal advice — "
        "confirm specific requirements with the bank or a consumer rights advisor."
    )
    story.append(Paragraph(
        f"<b>Disclaimer:</b> {disclaimer_text} Generated by SalaryBit.in on "
        f"{datetime.now().strftime('%d %b %Y')}.",
        disclaimer_style))
    story.append(Paragraph(
        "If you need to escalate beyond these letters: file a free complaint at cms.rbi.org.in "
        "under the RBI Integrated Ombudsman Scheme, or call the RBI helpline 14448.",
        small))

    doc.build(story)
    buf.seek(0)
    filename = f"salarybit-accident-claim-kit-{datetime.now().strftime('%Y%m%d')}.pdf"
    return Response(
        buf.read(), mimetype="application/pdf",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )


# ── SALARY CALCULATOR — AI OPTIMIZATION & NEGOTIATION REPORT ──
# The free calculator on /tools/salary-calculator.html stays free and
# untouched. This is an optional paid (Rs 29) add-on: the user's already-
# computed breakdown + a bit of context gets turned into a personalised AI
# report — same verify-then-generate pattern as the PF/Credit Rejection
# Decoders above.
SALARYAI_PRICE_PAISE = 2900  # Rs 29

SALARYAI_SYSTEM_PROMPT = """You are a senior compensation and personal-finance advisor in India,
preparing a short personalised report for a paying client who has just calculated their exact
in-hand salary breakdown using an online calculator and paid Rs 29 for an AI-written analysis of it.

You will be given: their computed monthly gross, basic, HRA, special+other allowances, employee PF,
professional tax, monthly income tax TDS, monthly in-hand salary, the tax regime used (old/new), the
city type (metro/non-metro), and optionally their years of experience, current role/title, and any
free-text context they added (e.g. an offer they're comparing against, or that they're negotiating a
raise).

Rules:
- Ground everything in the numbers actually given — do not invent CTC figures, company names, or
  market benchmarks you are not confident about. If you reference typical market ranges, caveat them
  as general and approximate.
- Be concrete and specific to their numbers (cite actual rupee figures back to them), not generic
  advice that could apply to anyone.
- If there's an obvious inefficiency in their specific numbers (e.g. old regime chosen but HRA/80C
  usage looks low so new regime may suit them better), call it out plainly.
- If they gave negotiation context (a competing offer, a raise ask, a promotion), give concrete
  talking points anchored to their actual take-home gap — not generic "know your worth" filler.
- This is general financial education, not tax, legal, or HR/negotiation advice — say so once,
  briefly, in the disclaimer field only.

Respond ONLY with a single JSON object (no markdown fences, no preamble), matching this exact shape:

{
  "money_story": "2-3 sentence plain-English narrative of where their money is actually going each month, using their real numbers",
  "regime_check": "1-2 sentences on whether their chosen regime (old/new) looks right for their numbers, or worth revisiting — say so plainly if you can't tell without more info",
  "optimization_ideas": [
    {"idea": "short imperative title", "detail": "1-2 sentences, specific to their numbers, with an estimated rupee impact where reasonable"}
  ],
  "negotiation_notes": "if the client gave negotiation/offer-comparison context, 2-4 concrete, numbers-anchored talking points; if not, a short note on what to bring next time for negotiation-specific advice (empty string is fine)",
  "one_year_outlook": "1-2 sentences: if they keep this exact structure for a year, what does that mean in real terms — stay strictly within what the numbers support",
  "disclaimer": "one sentence noting this is general financial education based on the numbers provided, not tax, legal, or HR advice"
}"""


def _call_claude_salaryai_report(case):
    claude_key = os.environ.get("ANTHROPIC_API_KEY")
    if not claude_key:
        raise RuntimeError("Server not configured. Missing ANTHROPIC_API_KEY.")

    user_content = json.dumps(case, indent=2)

    payload = json.dumps({
        "model": "claude-sonnet-4-6",
        "max_tokens": 1800,
        "system": SALARYAI_SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": user_content}]
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "x-api-key": claude_key,
            "anthropic-version": "2023-06-01"
        },
        method="POST"
    )

    with urllib.request.urlopen(req, timeout=60) as resp:
        result = json.loads(resp.read().decode("utf-8"))

    raw = "".join(
        block.get("text", "") for block in result.get("content", []) if block.get("type") == "text"
    ).strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.lower().startswith("json"):
            raw = raw[4:]
    return json.loads(raw)


@app.route("/api/create-salaryai-order", methods=["POST", "OPTIONS"])
def create_salaryai_order():
    if request.method == "OPTIONS":
        return "", 200
    try:
        order = rzp.order.create({
            "amount": SALARYAI_PRICE_PAISE,
            "currency": "INR",
            "receipt": f"salaryai_{os.urandom(4).hex()}",
        })
        return jsonify({
            "order_id": order["id"],
            "amount": order["amount"],
            "currency": order["currency"],
            "razorpay_key": os.environ.get("RAZORPAY_KEY_ID")
        })
    except Exception as e:
        print(f"create-salaryai-order error: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/verify-salaryai-payment", methods=["POST", "OPTIONS"])
def verify_salaryai_payment():
    """Verifies payment (or a promo bypass code for testing), then runs the
    Claude-generated salary optimisation & negotiation report on the client's
    computed breakdown and returns it in the same response — same pattern as
    verify-pfdecoder-payment."""
    if request.method == "OPTIONS":
        return "", 200
    data = request.get_json(silent=True) or {}

    promo_code = (data.get("promo_code") or "").strip()
    payment_id = None

    if promo_code and promo_code == PROMO_BYPASS_CODE:
        payment_id = f"promo_{os.urandom(4).hex()}"
        print(f"[salaryai] PROMO bypass unlock | code used")
    else:
        order_id = data.get("razorpay_order_id")
        payment_id = data.get("razorpay_payment_id")
        signature = data.get("razorpay_signature")

        if not all([order_id, payment_id, signature]):
            return jsonify({"success": False, "error": "Missing required fields."}), 400

        body = f"{order_id}|{payment_id}"
        expected = hmac.new(
            os.environ.get("RAZORPAY_KEY_SECRET", "").encode(),
            body.encode(),
            hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(str(expected), str(signature)):
            return jsonify({"success": False, "error": "Payment verification failed."}), 400

        print(f"[salaryai] paid unlock | payment_id={payment_id}")

    breakdown = data.get("breakdown") or {}
    case = {
        "monthly_gross": breakdown.get("gross"),
        "basic_salary": breakdown.get("basic"),
        "hra": breakdown.get("hra"),
        "special_and_other_allowances": breakdown.get("specialOther"),
        "employee_pf": breakdown.get("pf"),
        "professional_tax": breakdown.get("pt"),
        "monthly_income_tax_tds": breakdown.get("tax"),
        "monthly_inhand": breakdown.get("inhand"),
        "tax_regime": breakdown.get("regime"),
        "city_type": breakdown.get("city"),
        "years_of_experience": data.get("experience") or None,
        "current_role": data.get("role") or None,
        "additional_context": data.get("context") or None,
    }

    try:
        report = _call_claude_salaryai_report(case)
    except Exception as e:
        print(f"salaryai report generation error: {type(e).__name__}: {e}")
        return jsonify({
            "success": True,
            "payment_id": payment_id,
            "error": "Payment succeeded, but report generation failed. You will not be "
                     "charged again — contact support with this payment ID and we'll get "
                     "your report to you directly."
        })

    return jsonify({"success": True, "payment_id": payment_id, "report": report})

# ═══════════════════════════════════════════════════════════════════
# e-Khata Guide (PDF) — paid download, ₹99.
# Price is fixed server-side. Download access = HMAC-signed token issued ONLY after
# Razorpay signature check + payment fetch (captured, right order, ₹99).
# The PDF lives in _private/ (not published by GitHub Pages) and is served only here.
# ═══════════════════════════════════════════════════════════════════
EKHATA_PRICE_PAISE = 9900
EKHATA_TOKEN_TTL = 30 * 24 * 3600
EKHATA_PDF_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_private", "ekhata-guide.pdf")


def _ekhata_secret():
    return (os.environ.get("EKHATA_TOKEN_SECRET") or os.environ.get("RAZORPAY_KEY_SECRET") or "").encode()


def _ekhata_make_token(order_id, payment_id):
    exp = int(_time.time()) + EKHATA_TOKEN_TTL
    body = f"{order_id}|{payment_id}|{exp}"
    sig = hmac.new(_ekhata_secret(), body.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{body}|{sig}".encode()).decode().rstrip("=")


def _ekhata_read_token(token):
    """Returns (order_id, payment_id) for a valid, unexpired token, else None."""
    try:
        raw = base64.urlsafe_b64decode(str(token) + "=" * (-len(str(token)) % 4)).decode()
        order_id, payment_id, exp, sig = raw.split("|")
        body = f"{order_id}|{payment_id}|{exp}"
        good = hmac.new(_ekhata_secret(), body.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(good, sig) or int(exp) < int(_time.time()):
            return None
        return order_id, payment_id
    except Exception:
        return None


def _ekhata_ready():
    return os.path.isfile(EKHATA_PDF_PATH) and bool(os.environ.get("RAZORPAY_KEY_ID")) and bool(os.environ.get("RAZORPAY_KEY_SECRET"))


@app.route("/api/ekhata/status", methods=["GET", "OPTIONS"])
def ekhata_status():
    return jsonify({"available": _ekhata_ready()})


@app.route("/api/ekhata/create-order", methods=["POST", "OPTIONS"])
def ekhata_create_order():
    if request.method == "OPTIONS":
        return "", 200
    if not _ekhata_ready():
        return jsonify({"error": "Service temporarily unavailable. You have not been charged."}), 503
    try:
        order = rzp.order.create({
            "amount": EKHATA_PRICE_PAISE,  # hardcoded, never trust the client
            "currency": "INR",
            "receipt": f"ekhata_{os.urandom(5).hex()}",
            "notes": {"product": "ekhata-guide-pdf"},
        })
        return jsonify({"order_id": order["id"], "amount": order["amount"],
                        "currency": order["currency"], "razorpay_key": os.environ.get("RAZORPAY_KEY_ID")})
    except Exception as e:
        print(f"ekhata create-order error: {e}")
        return jsonify({"error": "Could not start payment. Please try again."}), 500


@app.route("/api/ekhata/verify", methods=["POST", "OPTIONS"])
def ekhata_verify():
    """Idempotent: re-verifying the same payment returns a token again, never a second order."""
    if request.method == "OPTIONS":
        return "", 200
    d = request.get_json(silent=True) or {}
    order_id, payment_id, sig = d.get("razorpay_order_id"), d.get("razorpay_payment_id"), d.get("razorpay_signature")
    if not all([order_id, payment_id, sig]):
        return jsonify({"success": False, "error": "Missing fields."}), 400
    expected = hmac.new(os.environ.get("RAZORPAY_KEY_SECRET", "").encode(),
                        f"{order_id}|{payment_id}".encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(str(expected), str(sig)):
        return jsonify({"success": False, "error": "Payment verification failed."}), 400
    try:
        pay = rzp.payment.fetch(payment_id)
        if pay.get("order_id") != order_id or pay.get("amount") != EKHATA_PRICE_PAISE or pay.get("currency") != "INR":
            return jsonify({"success": False, "error": "Payment details do not match."}), 400
        if pay.get("status") == "authorized":
            try:
                pay = rzp.payment.capture(payment_id, EKHATA_PRICE_PAISE)
            except Exception as ce:
                print(f"ekhata capture error: {ce}")
        if pay.get("status") != "captured":
            return jsonify({"success": False, "pending": True, "error": "Payment not confirmed yet."}), 202
    except Exception as e:
        print(f"ekhata verify error: {e}")
        return jsonify({"success": False, "error": "Could not confirm payment. Please contact support with your payment ID."}), 502
    return jsonify({"success": True, "token": _ekhata_make_token(order_id, payment_id), "payment_id": payment_id})


@app.route("/api/ekhata/session", methods=["POST", "OPTIONS"])
def ekhata_session():
    if request.method == "OPTIONS":
        return "", 200
    t = _ekhata_read_token((request.get_json(silent=True) or {}).get("token"))
    if not t:
        return jsonify({"valid": False}), 401
    return jsonify({"valid": True})


@app.route("/api/ekhata/download", methods=["POST", "OPTIONS"])
def ekhata_download():
    """Serves the PDF only for a valid paid token."""
    if request.method == "OPTIONS":
        return "", 200
    if not _ekhata_read_token((request.get_json(silent=True) or {}).get("token")):
        return jsonify({"error": "Payment required."}), 401
    if not os.path.isfile(EKHATA_PDF_PATH):
        return jsonify({"error": "File unavailable. Please contact support."}), 503
    from flask import send_file
    return send_file(EKHATA_PDF_PATH, mimetype="application/pdf", as_attachment=True,
                     download_name="e-Khata-Made-Easy-Karnataka-Guide.pdf")


# ═══════════════════════════════════════════════════════════════════
# 4-Question Insurance Guide (PDF) — paid download, ₹99.
# Price is fixed server-side. Download access = HMAC-signed token issued ONLY after
# Razorpay signature check + payment fetch (captured, right order, ₹99).
# The PDF in _private/ is AES-256 password-protected (the repo is public). The password
# lives only in the Railway env var INSGUIDE_PDF_PW; the server unlocks it in memory
# for paying buyers. Without that env var the product is "unavailable" and nobody is charged.
# ═══════════════════════════════════════════════════════════════════
INSGUIDE_PRICE_PAISE = 9900
INSGUIDE_TOKEN_TTL = 365 * 24 * 3600
INSGUIDE_PDF_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_private", "insurance-guide.pdf")
_insguide_cache = {}


def _insguide_make_token(order_id, payment_id, ttl=INSGUIDE_TOKEN_TTL):
    exp = int(_time.time()) + ttl
    body = f"insguide|{order_id}|{payment_id}|{exp}"
    sig = hmac.new(_ekhata_secret(), body.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{body}|{sig}".encode()).decode().rstrip("=")


def _insguide_read_token(token):
    """Returns (order_id, payment_id) for a valid, unexpired insurance-guide token, else None."""
    try:
        raw = base64.urlsafe_b64decode(str(token) + "=" * (-len(str(token)) % 4)).decode()
        prod, order_id, payment_id, exp, sig = raw.split("|")
        if prod != "insguide":
            return None
        body = f"{prod}|{order_id}|{payment_id}|{exp}"
        good = hmac.new(_ekhata_secret(), body.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(good, sig) or int(exp) < int(_time.time()):
            return None
        return order_id, payment_id
    except Exception:
        return None


def _insguide_pdf_bytes():
    """Unlocks the protected PDF in memory (cached). Returns bytes or None."""
    if "pdf" in _insguide_cache:
        return _insguide_cache["pdf"]
    pw = os.environ.get("INSGUIDE_PDF_PW", "")
    if not pw or not os.path.isfile(INSGUIDE_PDF_PATH):
        return None
    try:
        doc = fitz.open(INSGUIDE_PDF_PATH)
        if doc.needs_pass and not doc.authenticate(pw):
            print("insguide: wrong INSGUIDE_PDF_PW")
            return None
        data = doc.tobytes(encryption=fitz.PDF_ENCRYPT_NONE)
        doc.close()
        _insguide_cache["pdf"] = data
        return data
    except Exception as e:
        print(f"insguide unlock error: {e}")
        return None


def _insguide_ready():
    return (_insguide_pdf_bytes() is not None
            and bool(os.environ.get("RAZORPAY_KEY_ID")) and bool(os.environ.get("RAZORPAY_KEY_SECRET")))


@app.route("/api/insguide/status", methods=["GET", "OPTIONS"])
def insguide_status():
    return jsonify({"available": _insguide_ready()})


@app.route("/api/insguide/create-order", methods=["POST", "OPTIONS"])
def insguide_create_order():
    if request.method == "OPTIONS":
        return "", 200
    if not _insguide_ready():
        return jsonify({"error": "Service temporarily unavailable. You have not been charged."}), 503
    try:
        order = rzp.order.create({
            "amount": INSGUIDE_PRICE_PAISE,  # hardcoded, never trust the client
            "currency": "INR",
            "receipt": f"insg_{os.urandom(5).hex()}",
            "notes": {"product": "insurance-guide-pdf"},
        })
        return jsonify({"order_id": order["id"], "amount": order["amount"],
                        "currency": order["currency"], "razorpay_key": os.environ.get("RAZORPAY_KEY_ID")})
    except Exception as e:
        print(f"insguide create-order error: {e}")
        return jsonify({"error": "Could not start payment. Please try again."}), 500


@app.route("/api/insguide/verify", methods=["POST", "OPTIONS"])
def insguide_verify():
    """Idempotent: re-verifying the same payment returns a token again, never a second order."""
    if request.method == "OPTIONS":
        return "", 200
    d = request.get_json(silent=True) or {}
    order_id, payment_id, sig = d.get("razorpay_order_id"), d.get("razorpay_payment_id"), d.get("razorpay_signature")
    if not all([order_id, payment_id, sig]):
        return jsonify({"success": False, "error": "Missing fields."}), 400
    expected = hmac.new(os.environ.get("RAZORPAY_KEY_SECRET", "").encode(),
                        f"{order_id}|{payment_id}".encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(str(expected), str(sig)):
        return jsonify({"success": False, "error": "Payment verification failed."}), 400
    try:
        pay = rzp.payment.fetch(payment_id)
        if pay.get("order_id") != order_id or pay.get("amount") != INSGUIDE_PRICE_PAISE or pay.get("currency") != "INR":
            return jsonify({"success": False, "error": "Payment details do not match."}), 400
        if pay.get("status") == "authorized":
            try:
                pay = rzp.payment.capture(payment_id, INSGUIDE_PRICE_PAISE)
            except Exception as ce:
                print(f"insguide capture error: {ce}")
        if pay.get("status") != "captured":
            return jsonify({"success": False, "pending": True, "error": "Payment not confirmed yet."}), 202
    except Exception as e:
        print(f"insguide verify error: {e}")
        return jsonify({"success": False, "error": "Could not confirm payment. Please contact support with your payment ID."}), 502
    return jsonify({"success": True, "token": _insguide_make_token(order_id, payment_id), "payment_id": payment_id})


# One-off owner test code (only its SHA-256 is stored here, so the code cannot be read from the repo).
# Gives a 24-hour download token without payment, and stops working after the expiry below.
INSGUIDE_PROMO_SHA256 = "bc02402997f2860545874bc57fcba93a7d2255d9c903e8cd89ae9373e1409824"
INSGUIDE_PROMO_EXPIRES = 1798568940  # 2026-12-29 23:59 IST


@app.route("/api/insguide/redeem", methods=["POST", "OPTIONS"])
def insguide_redeem():
    if request.method == "OPTIONS":
        return "", 200
    if not _insguide_ready():
        return jsonify({"success": False, "error": "Service temporarily unavailable."}), 503
    code = str((request.get_json(silent=True) or {}).get("code", "")).strip().upper()
    good = hmac.compare_digest(hashlib.sha256(code.encode()).hexdigest(), INSGUIDE_PROMO_SHA256)
    if not good:
        return jsonify({"success": False, "error": "That code is not valid."}), 400
    if _time.time() > INSGUIDE_PROMO_EXPIRES:
        return jsonify({"success": False, "error": "That code has expired."}), 410
    print("insguide: promo code redeemed")
    return jsonify({"success": True, "token": _insguide_make_token("promo", "promo", 24 * 3600)})


@app.route("/api/insguide/session", methods=["POST", "OPTIONS"])
def insguide_session():
    if request.method == "OPTIONS":
        return "", 200
    if not _insguide_read_token((request.get_json(silent=True) or {}).get("token")):
        return jsonify({"valid": False}), 401
    return jsonify({"valid": True})


@app.route("/api/insguide/download", methods=["POST", "OPTIONS"])
def insguide_download():
    """Serves the PDF only for a valid paid token."""
    if request.method == "OPTIONS":
        return "", 200
    if not _insguide_read_token((request.get_json(silent=True) or {}).get("token")):
        return jsonify({"error": "Payment required."}), 401
    data = _insguide_pdf_bytes()
    if data is None:
        return jsonify({"error": "File unavailable. Please contact support."}), 503
    return Response(data, mimetype="application/pdf",
                    headers={"Content-Disposition": 'attachment; filename="4-Question-Insurance-Guide.pdf"'})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)

