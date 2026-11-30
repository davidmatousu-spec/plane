"""
Datová migrace: štítky obchodních oblastí ("Oblast Sankot/Mišík/Pertl/Praha", "Mimo oblasti")
pro všechna issues projektu PASPORTY, která mají v popisu GPS souřadnice nebo odkaz na mapu.

- Založí v projektu všech 5 štítků (barvy jako v aplikaci pasport-web). Ručně založený štítek
  se stejným názvem převezme. Štítek se pozná podle external_source/external_id.
- Issue, které už nějaký štítek oblasti má, přeskočí.
- Smazaná (soft-deleted) issues vynechává. Do historie issue nezapisuje, webhooky nespouští.
- Polygony: plane/utils/data/oblasti.geojson (stejné jako mapa v pasport-web).
- Parser souřadnic a bod-v-polygonu jsou tu zamrzlá kopie plane/utils/oblasti.py
  (raw SQL, žádné Issue.objects ani .save() - viz 0120). Nevratná.
"""
import json
import re
import uuid
from pathlib import Path

from django.db import migrations
from lxml import html as lxml_html

PROJECT_ID = "5e551296-ba0b-413a-b80e-edaf59a6b1e8"  # PASPORTY
SOURCE = "plane-oblasti"
OUTSIDE = "mimo"
LABELS = {
    "1": ("Oblast Sankot", "#2589DE"),
    "2": ("Oblast Mišík", "#F5B600"),
    "3": ("Oblast Pertl", "#8E24AA"),
    "4": ("Oblast Praha", "#A7ABB2"),
    OUTSIDE: ("Mimo oblasti", "#4B5563"),
}
DATA_FILE = Path(__file__).resolve().parents[2] / "utils" / "data" / "oblasti.geojson"

# --- zamrzlá kopie parseru z plane/utils/oblasti.py ---
_NUM = r"-?\d{1,3}\.\d{3,}"
_PAIR_RE = re.compile(rf"(?<![\d.])({_NUM})\s*°?\s*([NS])?\s*(?:[,;]\s*|\s+)({_NUM})\s*°?\s*([EW])?(?![\d.])", re.I)
_LABELED_LINE_RE = re.compile(r"^\s*(?:sou[rř]adnice|gps)\b[^:]*:\s*(.*)$", re.I)
_GOOGLE_PIN_RE = re.compile(rf"!3d({_NUM})!4d({_NUM})")
_GOOGLE_QUERY_RE = re.compile(rf"[?&](?:q|query|ll|destination|center)=({_NUM})(?:,|%2C)\s*({_NUM})", re.I)
_GOOGLE_AT_RE = re.compile(rf"@({_NUM}),({_NUM})")
_MAPY_XY_RE = re.compile(rf"[?&]x=({_NUM}).*?[?&]y=({_NUM})", re.I)
_MAPY_YX_RE = re.compile(rf"[?&]y=({_NUM}).*?[?&]x=({_NUM})", re.I)
_MAPY_COOR_RE = re.compile(rf"id=({_NUM})(?:,|%2C)({_NUM})", re.I)
_BLOCK_TAGS = {
    "p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "ul", "ol", "pre",
    "blockquote", "table", "tbody", "thead", "tr", "td", "th", "hr",
}


def _valid_point(lat, lng):
    if 12.0 <= lat <= 19.0 and 48.4 <= lng <= 51.2:
        lat, lng = lng, lat
    if -90 <= lat <= 90 and -180 <= lng <= 180 and not (lat == 0 and lng == 0):
        return round(lat, 6), round(lng, 6)
    return None


def _pair_from_text(text):
    for match in _PAIR_RE.finditer(text):
        lat, ns, lng, ew = float(match.group(1)), match.group(2), float(match.group(3)), match.group(4)
        if ns and ns.upper() == "S":
            lat = -abs(lat)
        if ew and ew.upper() == "W":
            lng = -abs(lng)
        point = _valid_point(lat, lng)
        if point:
            return point
    return None


def _point_from_url(url):
    if not url:
        return None
    lowered = url.lower()
    if "google" in lowered or "goo.gl" in lowered:
        for pattern in (_GOOGLE_PIN_RE, _GOOGLE_QUERY_RE, _GOOGLE_AT_RE):
            match = pattern.search(url)
            if match:
                point = _valid_point(float(match.group(1)), float(match.group(2)))
                if point:
                    return point
    if "mapy." in lowered:
        match = _MAPY_XY_RE.search(url)
        if match:
            return _valid_point(float(match.group(2)), float(match.group(1)))
        match = _MAPY_YX_RE.search(url)
        if match:
            return _valid_point(float(match.group(1)), float(match.group(2)))
        match = _MAPY_COOR_RE.search(url)
        if match:
            return _valid_point(float(match.group(2)), float(match.group(1)))
    return None


def _extract_coordinates(description_html):
    if not description_html or not description_html.strip():
        return None
    try:
        root = lxml_html.fromstring(description_html)
    except Exception:
        return None
    links = [a.get("href") or "" for a in root.iter("a")]
    for element in root.iter():
        if element.tag in _BLOCK_TAGS:
            element.text = "\n" + (element.text or "")
            element.tail = "\n" + (element.tail or "")
        elif element.tag == "br":
            element.tail = "\n" + (element.tail or "")
    lines = [line for line in (" ".join(raw.split()) for raw in root.text_content().split("\n")) if line]
    for line in lines:
        match = _LABELED_LINE_RE.match(line)
        if match:
            point = _pair_from_text(match.group(1))
            if point:
                return point
    for url in links + [word for line in lines for word in line.split() if word.lower().startswith("http")]:
        point = _point_from_url(url)
        if point:
            return point
    for line in lines:
        point = _pair_from_text(line)
        if point:
            return point
    return None


def _load_regions():
    data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    regions = []
    for feature in data["features"]:
        geometry = feature["geometry"]
        polygons = [geometry["coordinates"]] if geometry["type"] == "Polygon" else geometry["coordinates"]
        xs = [p[0] for polygon in polygons for p in polygon[0]]
        ys = [p[1] for polygon in polygons for p in polygon[0]]
        regions.append((str(feature["properties"]["kod"]), polygons, (min(xs), min(ys), max(xs), max(ys))))
    return regions


def _ring_contains(ring, x, y):
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def _region_key(regions, lat, lng):
    for key, polygons, (min_x, min_y, max_x, max_y) in regions:
        if not (min_x <= lng <= max_x and min_y <= lat <= max_y):
            continue
        for polygon in polygons:
            if _ring_contains(polygon[0], lng, lat) and not any(_ring_contains(h, lng, lat) for h in polygon[1:]):
                return key
    return OUTSIDE


# --- migrace ---


def backfill_region_labels(apps, schema_editor):
    if not DATA_FILE.exists():
        # Nahlas spadnout - tiché přeskočení by migraci označilo za provedenou a backfill by se ztratil
        raise RuntimeError(f"Oblasti: chybí datový soubor {DATA_FILE}")
    regions = _load_regions()

    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT workspace_id FROM projects WHERE id = %s AND deleted_at IS NULL", [PROJECT_ID])
        row = cursor.fetchone()
        if row is None:
            print("\n  -> Oblasti: projekt PASPORTY neexistuje, přeskakuji")
            return
        workspace_id = row[0]

        label_ids = {}
        for key, (name, color) in LABELS.items():
            cursor.execute(
                "SELECT id FROM labels WHERE project_id = %s AND external_source = %s AND external_id = %s"
                " AND deleted_at IS NULL",
                [PROJECT_ID, SOURCE, key],
            )
            found = cursor.fetchone()
            if found is None:
                cursor.execute(
                    "SELECT id FROM labels WHERE project_id = %s AND lower(name) = lower(%s) AND deleted_at IS NULL",
                    [PROJECT_ID, name],
                )
                found = cursor.fetchone()
                if found is not None:
                    cursor.execute(
                        "UPDATE labels SET external_source = %s, external_id = %s WHERE id = %s",
                        [SOURCE, key, found[0]],
                    )
            if found is None:
                cursor.execute(
                    "SELECT COALESCE(MAX(sort_order), 55535) FROM labels WHERE project_id = %s", [PROJECT_ID]
                )
                sort_order = cursor.fetchone()[0] + 10000
                new_id = uuid.uuid4()
                cursor.execute(
                    "INSERT INTO labels (id, created_at, updated_at, deleted_at, created_by_id, updated_by_id,"
                    " workspace_id, project_id, parent_id, name, description, color, sort_order,"
                    " external_source, external_id)"
                    " VALUES (%s, now(), now(), NULL, NULL, NULL, %s, %s, NULL, %s, '', %s, %s, %s, %s)",
                    [new_id, workspace_id, PROJECT_ID, name, color, sort_order, SOURCE, key],
                )
                found = (new_id,)
            label_ids[key] = found[0]

        cursor.execute(
            "SELECT DISTINCT issue_id FROM issue_labels WHERE label_id = ANY(%s) AND deleted_at IS NULL",
            [list(label_ids.values())],
        )
        already_labeled = {r[0] for r in cursor.fetchall()}

        cursor.execute(
            "SELECT id, description_html FROM issues WHERE project_id = %s AND deleted_at IS NULL", [PROJECT_ID]
        )
        issues = cursor.fetchall()

        counts = {key: 0 for key in LABELS}
        without_point = skipped = 0
        rows = []
        for issue_id, description_html in issues:
            if issue_id in already_labeled:
                skipped += 1
                continue
            point = _extract_coordinates(description_html)
            if point is None:
                without_point += 1
                continue
            key = _region_key(regions, *point)
            counts[key] += 1
            rows.append([uuid.uuid4(), issue_id, label_ids[key], PROJECT_ID, workspace_id])

        cursor.executemany(
            "INSERT INTO issue_labels (id, created_at, updated_at, deleted_at, created_by_id, updated_by_id,"
            " issue_id, label_id, project_id, workspace_id)"
            " VALUES (%s, now(), now(), NULL, NULL, NULL, %s, %s, %s, %s)",
            rows,
        )

    print(f"\n  -> Oblasti: štítek doplněn u {len(rows)} z {len(issues)} issues projektu PASPORTY")
    for key, (name, _) in LABELS.items():
        print(f"     {name}: {counts[key]}")
    print(f"     bez souřadnic v popisu: {without_point}, už měly štítek oblasti: {skipped}")


class Migration(migrations.Migration):
    dependencies = [
        ("db", "0129_issue_firmly_ordered_at_invoice_date"),
    ]

    operations = [
        migrations.RunPython(
            backfill_region_labels,
            reverse_code=migrations.RunPython.noop,
        ),
    ]
