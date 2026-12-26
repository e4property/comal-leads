"""
Comal County TX foreclosure leads.

1. comalcounty.gov/213/Foreclosure-Sales links one PDF per upcoming sale date (scanned pages).
2. Pages are read with Tesseract (cached per file, so an unchanged PDF is not read twice).
3. Each notice is matched to a home on Comal AD eSearch by street address, else by owner name.
Records are only added or updated here. Nothing is removed by date (see removed.py).
"""
import hashlib, io, json, logging, re, time, urllib.request
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import fitz
import pytesseract
from PIL import Image
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait

import notice_parse as np
from removed import drop_removed

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger(__name__)

PAGE = "https://www.comalcounty.gov/213/Foreclosure-Sales"
CAD = "https://esearch.comalad.org/"
RECORDS = Path("dashboard/records.json")
CACHE = Path("data/cache")
pytesseract.pytesseract.tesseract_cmd = r"C:\Program Files\Tesseract-OCR\tesseract.exe"

START_RE = re.compile(r"NOTICE OF [A-Z'’\[\] ]{0,40}SALE|Notice of (?:Substitute )?(?:Trustee|Foreclosure)[A-Za-z'’ ]{0,20}Sale"
                      r"|NOTICE OF FORECLOSURE|Deed of Trust Date:|APPOINTMENT OF SUB|NOTICE OF ACCELERATION|CAUSE NO")
SUFFIXES = {"JR", "SR", "II", "III", "IV", "AND", "SPOUSE", "HUSBAND", "WIFE"}


def fetch_url(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    return urllib.request.urlopen(req, timeout=180).read()


def sale_pdfs(today):
    html = fetch_url(PAGE).decode("utf-8", "replace")
    found = {}
    for path, month, day, year in re.findall(r'(/DocumentCenter/View/\d+/([A-Za-z]+)-(\d{1,2})[a-z]{0,2}-(\d{4})-Foreclosure-Sales)', html):
        sale = datetime.strptime(f"{month} {day} {year}", "%B %d %Y").date()
        if sale >= today:
            found[sale] = "https://www.comalcounty.gov" + path
    return sorted(found.items())


def read_pages(pdf):
    CACHE.mkdir(parents=True, exist_ok=True)
    cached = CACHE / (hashlib.sha1(pdf).hexdigest()[:16] + ".json")
    if cached.exists():
        return json.loads(cached.read_text(encoding="utf-8"))
    pages = []
    for page in fitz.open(stream=pdf, filetype="pdf"):
        text = page.get_text()
        if len(text.strip()) < 200:
            pix = page.get_pixmap(dpi=220, colorspace=fitz.csGRAY)
            text = pytesseract.image_to_string(Image.open(io.BytesIO(pix.tobytes("png"))), config="--psm 6")
        pages.append(text)
    cached.write_text(json.dumps(pages), encoding="utf-8")
    return pages


def split_blocks(pages):
    starts = [0]
    for i, text in enumerate(pages[1:], 1):
        flat = " ".join(text.split())
        titled = START_RE.search(flat[:500]) or (re.search(r"Grantor\(s\)\s*:", flat) and re.search(r"Property Address\s*:", flat))
        if titled and not re.search(r"[Pp]age\s*[2-9]\s*of\s*\d", text):
            starts.append(i)
    return ["\n".join(pages[a:b]) for a, b in zip(starts, starts[1:] + [len(pages)])]


def get_driver():
    opts = Options()
    for a in ("--headless=new", "--no-sandbox", "--disable-gpu", "--window-size=1280,1600"):
        opts.add_argument(a)
    return webdriver.Chrome(options=opts)


SET = """function setVal(el, v){const s=Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype,'value').set;
 s.call(el,v); el.dispatchEvent(new Event('input',{bubbles:true})); el.dispatchEvent(new Event('change',{bubbles:true}));}
 for (const [n,v] of Object.entries(arguments[0])){const el=document.querySelector('input[name="'+n+'"]'); if(el) setVal(el,v);}
 document.dispatchEvent(new MouseEvent('mousemove',{bubbles:true,clientX:100,clientY:100}));"""


def cad_search(drv, fields):
    """Real-property rows as dicts, or [] when nothing / no answer."""
    drv.get(CAD); time.sleep(2)
    drv.execute_script("const a=Array.from(document.querySelectorAll('a')).find(a=>a.textContent.trim()==='Advanced'); if(a) a.click();")
    time.sleep(1)
    drv.execute_script(SET, fields); time.sleep(0.5)
    drv.execute_script("if (typeof AdvancedSearch === 'function') AdvancedSearch();")
    try:
        WebDriverWait(drv, 25).until(lambda d: "/search/result" in d.current_url)
    except Exception:
        log.warning(f"  CAD gave no result page for {fields}")
        return []
    time.sleep(2.5)
    rows = drv.execute_script("""const t=document.querySelector('table'); if(!t) return [];
      return Array.from(t.querySelectorAll('tbody tr')).map(tr=>Array.from(tr.querySelectorAll('td')).map(td=>td.innerText.trim()));""") or []
    return [{"prop_id": r[2], "owner": r[5], "situs": " ".join(r[7].split()), "legal": r[8], "value": re.sub(r"\D", "", r[9])}
            for r in rows if len(r) > 9 and r[4].upper().startswith("R")]


def name_words(text):
    return {w for w in re.findall(r"[A-Z]{3,}", text.upper()) if w not in SUFFIXES}


def numbers(text, word):
    return set(re.findall(rf"\b(?:{word})\s*[-#]?\s*(\d+|[A-Z]\b)", text.upper()))


def conflicts(block, legal):
    """True when the account is plainly a different lot than the one in the notice."""
    for word in ("LOTS?", "BLOCK|BLK"):
        have, want = numbers(legal, word), numbers(block, word)
        if have and want and not have & want:
            return True
    return False


def confirms(block, legal):
    """True when lot, block and subdivision name of the account all appear in the notice."""
    words = [w for w in re.findall(r"[A-Z]{4,}", legal.upper().split(",")[0]) if w not in {"BLOCK", "PHASE", "UNIT", "ACRES"}]
    return bool(numbers(legal, "LOTS?") & numbers(block, "LOTS?")) and not conflicts(block, legal) \
        and bool(words) and all(w in block.upper() for w in words)


def match(drv, owner, street, block):
    """(cad_row, flags) -- only unambiguous matches that do not contradict the notice's lot are accepted."""
    if street:
        t = street.upper().split()
        if len(t) >= 2 and t[0].isdigit():
            name = " ".join(t[1:-1]) if len(t) > 2 else t[1]
            rows = [r for r in cad_search(drv, {"StreetNumber": t[0], "StreetName": name})
                    if r["situs"].upper().startswith(t[0] + " ") and not conflicts(block, r["legal"])]
            if len(rows) == 1:
                differs = owner and not (name_words(owner) & name_words(rows[0]["owner"]))
                return rows[0], (["OWNER DIFFERS FROM NOTICE - VERIFY"] if differs else [])
    if owner and re.search(r"\b(LLC|INC|LP|LTD|CORP)\b", owner, re.I):
        company = re.split(r",|\bLLC\b|\bINC\b|\bLP\b|\bLTD\b|\bCORP\b", owner, flags=re.I)[0].strip()
        rows = [r for r in cad_search(drv, {"OwnerName": company}) if not conflicts(block, r["legal"])]
        if len(rows) > 1:
            rows = [r for r in rows if confirms(block, r["legal"])]
        if len(rows) == 1:
            return rows[0], ["ADDRESS MATCHED BY NAME - VERIFY"]
    elif owner:
        people = re.split(r"\s+(?:and|AND)\s+|,|&", owner)
        words = [w for w in re.split(r"[ .]+", people[0]) if len(w) > 1 and w.upper() not in SUFFIXES]
        if len(words) >= 2:
            rows = cad_search(drv, {"OwnerName": f"{words[-1]} {words[0]}"})
            first = {p.split()[0].upper() for p in people[1:] if p.split()} - SUFFIXES
            if not rows and first:        # account may be in the co-borrower's name only
                rows = cad_search(drv, {"OwnerName": words[-1]})
                rows = [r for r in rows if first & set(re.findall(r"[A-Z]+", r["owner"].upper()))]
            rows = [r for r in rows if not conflicts(block, r["legal"])]
            if len(rows) > 1:
                rows = [r for r in rows if confirms(block, r["legal"])] or \
                       [r for r in rows if first & set(re.findall(r"[A-Z]+", r["owner"].upper()))]
            if not rows:          # last name only, accepted only when lot, block and subdivision all agree
                rows = [r for r in cad_search(drv, {"OwnerName": words[-1]}) if confirms(block, r["legal"])]
            if len(rows) == 1:
                return rows[0], ["ADDRESS MATCHED BY NAME - VERIFY"]
    return None, []


GRANTOR_RE = re.compile(r"(?:Grantor(?:\(s\))?\s*:\s*(.{5,70}?)\s+(?=Beneficiary|Original))|(?:executed by\s+(.{5,70}?),\s*(?:husband|as Borrower))")


OWNER_RES = [re.compile(p) for p in (
    r"Mortgagor\(s\)\s*:\s*[\d/]{6,10}\s+(.{4,110}?)\s+Original\b",
    r"WHEREAS,? on [A-Za-z]+ \d{1,2}, ?\d{4}, (.{4,110}?),? (?:HUSBAND AND WIFE|A MARRIED|AS GRANTOR)",
    r"executed by ([A-Z][A-Za-z .']{3,60}?)\s*\(.{0,3}Borrower",
)]


def address_of(block):
    street, city, zip_, _ = np.extract_address(block)
    if not street:
        m = re.search(r"(?:Property Address|commonly known as|Reported Address)\W{0,4}(\d{1,6} [A-Za-z0-9 .'#]+?),?\s+"
                      r"(New Braunfels|Canyon Lake|Spring Branch|Bulverde|Garden Ridge|Fischer|San Antonio),?\s+(?:TX|Texas)\s*(\d{5})?",
                      " ".join(block.split()), re.I)
        if m:
            street, city, zip_ = m.group(1), m.group(2).title(), m.group(3) or ""
    return street, city, zip_


def owner_of(block):
    flat = " ".join(block.split())
    found = next((m.group(1) for m in (rx.search(flat) for rx in OWNER_RES) if m), "")
    owner = found or np.extract_owner(block) or ""
    if not owner:
        m = GRANTOR_RE.search(" ".join(block.split()))
        owner = (m.group(1) or m.group(2)) if m else ""
    owner = re.split(r"\s+Original\b", owner)[0]
    return re.sub(r"^[^A-Za-z]+", "", owner).strip(" ,;")


def lender_of(block, owner):
    lender = np.extract_lender(block) or ""
    return "" if lender[:1].islower() or (owner and owner.split()[-1].lower() in lender.lower()) else lender


def split_situs(situs):
    m = re.match(r"(.+?),\s*([A-Za-z .]+?),?\s+TX\s*(\d{5})?", situs)
    return (m.group(1), m.group(2).strip().title(), m.group(3) or "") if m else (situs, "", "")


def main():
    now = datetime.now(ZoneInfo("America/Chicago"))
    today, run_ts = now.date(), datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    existing = {}
    if RECORDS.exists():
        existing = {r["doc_number"]: r for r in json.loads(RECORDS.read_text(encoding="utf-8"))}
    pdfs = sale_pdfs(today)
    if not pdfs:
        log.error("No upcoming sale PDF found on the county page -- leaving records as they are")
        return
    drv = get_driver()
    new = 0
    try:
        for sale, url in pdfs:
            blocks = split_blocks(read_pages(fetch_url(url)))
            log.info(f"{sale}: {len(blocks)} notices")
            done = set()
            for block in blocks:
                owner = owner_of(block)
                street, city, zip_ = address_of(block)
                if not owner and not street:
                    log.info(f"  skipped, no name or address read: {' '.join(block.split())[:80]}")
                    continue
                key = hashlib.sha1(f"{owner}|{street}".upper().encode()).hexdigest()[:10]
                if key in done:
                    continue
                done.add(key)
                known = next((r for r in existing.values() if r.get("notice_key") == key), None)
                if known:
                    known["sale_date"] = sale.strftime("%m/%d/%Y")
                    continue
                row, flags = match(drv, owner, street, block)
                if re.search(r"\bCONDOMINIUM PROJECT\b", block, re.I) or (row and re.search(r"\bCONDO", row["legal"], re.I)):
                    continue
                if row:
                    legal = row["legal"]
                else:
                    lot, blk, sub, _ = np.extract_legal_lot_block(block)
                    legal = " ".join(x for x in (f"Lot {lot}" if lot else "", f"Block {blk}" if blk else "", sub or "") if x)
                address = street
                if row:
                    address, city, zip_ = split_situs(row["situs"])
                doc = "CM-" + (row["prop_id"] if row else key)
                if doc in existing:
                    rec = existing[doc]
                    rec["sale_date"] = sale.strftime("%m/%d/%Y")
                    rec["notice_key"] = key
                    for field, value in (("lender", lender_of(block, owner)), ("loan_amount", np.extract_loan_amount(block))):
                        rec[field] = rec.get(field) or value
                    continue
                if not address:
                    flags.append("NO ADDRESS - LEGAL DESC ONLY")
                existing[doc] = {
                    "doc_number": doc, "county": "comal", "type": "NOF", "source": "comal_pdf",
                    "owner": (owner or (row["owner"] if row else "")).title(), "address": address, "city": city, "zip": zip_,
                    "date_filed": "", "legal_desc": legal, "sale_date": sale.strftime("%m/%d/%Y"), "days_until_sale": None,
                    "lender": lender_of(block, owner), "loan_amount": np.extract_loan_amount(block),
                    "loan_date": np.extract_loan_date(block), "prop_id": row["prop_id"] if row else "",
                    "appraised_value": row["value"] if row else "", "notice_key": key, "pdf_url": url,
                    "ghl_tag": "comal_lead", "dash_dispo": "new", "ghl_pushed": False, "ghl_id": "", "duplicate": False,
                    "run_ts": run_ts, "is_new": True, "flags": ["NEW"] + flags, "score": 8 if address else 4,
                }
                new += 1
    finally:
        drv.quit()
    for r in existing.values():
        if r.get("sale_date"):
            r["days_until_sale"] = (datetime.strptime(r["sale_date"], "%m/%d/%Y").date() - today).days
    final = drop_removed(sorted(existing.values(), key=lambda r: (r.get("days_until_sale") is None, r.get("days_until_sale") or 0)))
    RECORDS.write_text(json.dumps(final, ensure_ascii=False, indent=1), encoding="utf-8")
    log.info(f"{new} new leads; {len(final)} total")


if __name__ == "__main__":
    main()
