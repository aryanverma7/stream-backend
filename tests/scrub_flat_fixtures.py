"""Remove personal data from the saved flat-site pages in tests/fixtures/flats before committing them:
owner, agent and company names, owner/user ids, agent links and photos, phone numbers (masked too)
and email fields. Run after saving a new page: python3 tests/scrub_flat_fixtures.py"""
import json
import os
import re

D = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "flats")
NAME_KEYS = {"CONTACT_NAME", "CONTACT_COMPANY_NAME", "BRAND_NAME", "oname", "companyname", "contName",
             "caCompNameD", "ownerName"}  # builder/developer names are public project data, kept
URL_KEYS = {"DEALER_PHOTO_URL", "DEALER_SEO_URL", "userPhoto", "agentDetailUrl", "imgUrl"}  # imgUrl: MB agent photo
ID_KEYS = {"oid", "actualOwner", "ownerId", "smouuid", "pEmailuuid"}
PERSONAL = re.compile(r"mobile|email|phone", re.I)
PHONE = re.compile(r"(?:\+91[- ]?)?(?<!\w)[6-9][\dXx*]{9}(?!\w)")
EMAIL = re.compile(r"[\w.%+-]+@[\w-]+\.[\w.-]+")
PLACEHOLDER = "Sample Agent"


def _text(v):
    if isinstance(v, str) and not v.isdigit():
        return EMAIL.sub("", PHONE.sub("0000000000", v))
    return v


def _walk(n, names):
    if isinstance(n, list):
        return [_walk(v, names) for v in n]
    if not isinstance(n, dict):
        return _text(n)
    out = {}
    for k, v in n.items():
        if isinstance(v, (dict, list)):
            out[k] = _walk(v, names)
        elif v is None or v == "" or isinstance(v, bool):
            out[k] = v
        elif k in NAME_KEYS or (k == "name" and "userPhoto" in n):
            names.add(str(v).strip())
            out[k] = PLACEHOLDER
        elif k in URL_KEYS:
            out[k] = ""
        elif k in ID_KEYS or PERSONAL.search(k):
            out[k] = "0" if isinstance(v, str) else 0
        else:
            out[k] = _text(v)
    return out


def scrub(text: str, kind: str, names: set) -> str:
    if kind == "json":
        return json.dumps(_walk(json.loads(text), names), ensure_ascii=False)
    names.update(v.strip() for v in re.findall(r'(?i)\b(?:data-)?(?:username|urlslug)\s*=\s*"([^"]*)"', text))
    text = re.sub(r'(?i)(\b(?:data-)?(?:username|urlslug)\s*=\s*)"[^"]*"', rf'\1"{PLACEHOLDER}"', text)
    text = re.sub(r'(?i)(\b(?:data-)?(?:user|createdby|mobilenumber|brokerimagepath)\s*=\s*)"[^"]*"', r'\1""', text)
    text = re.sub(r"tel:\+?\d+", "tel:0000000000", text)
    return EMAIL.sub("", PHONE.sub("0000000000", text))


def _values(n, sub):
    """Apply sub to every string value (never to a key)."""
    if isinstance(n, list):
        return [_values(v, sub) for v in n]
    if isinstance(n, dict):
        return {k: _values(v, sub) for k, v in n.items()}
    return sub(n) if isinstance(n, str) else n


def name_pattern(names):
    """A scrubbed name still present elsewhere (a URL slug, a description, a card's visible text).
    None when there is no name: an empty alternation would match every word boundary."""
    names = sorted((n for n in names if len(n) >= 4 and n != PLACEHOLDER), key=len, reverse=True)
    if not names:
        return None
    return re.compile(r"\b(?:" + "|".join(re.escape(n).replace(r"\ ", r"[\s-]+") for n in names) + r")\b", re.I)


def main():
    names: set[str] = set()
    files = {}
    for f in sorted(os.listdir(D)):
        kind = f.rsplit(".", 1)[-1]
        if kind in ("json", "html"):
            with open(os.path.join(D, f), encoding="utf-8") as fh:
                files[f] = (kind, scrub(fh.read(), kind, names))
    pat = name_pattern(names)
    for f, (kind, text) in files.items():
        if pat is None:
            pass
        elif kind == "json":
            text = json.dumps(_values(json.loads(text), lambda s: pat.sub(PLACEHOLDER, s)), ensure_ascii=False)
        else:
            text = pat.sub(PLACEHOLDER, text)
        with open(os.path.join(D, f), "w", encoding="utf-8") as fh:
            fh.write(text)
    print(f"{len(files)} files, {len(names)} names scrubbed")


if __name__ == "__main__":
    main()
