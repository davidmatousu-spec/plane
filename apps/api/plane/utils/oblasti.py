"""
Obchodní oblasti (rajony) -> štítky u issue.

Polygony jsou zkopírované z aplikace pasport-web (repo app-neuplne-projekty,
supabase/migrations/create_oblasti.sql), takže Plane zařazuje body stejně jako mapa v aplikaci.
Data: plane/utils/data/oblasti.geojson (4 rajony podle okresů, EPSG:4326, souřadnice [lng, lat]).

Když se v aplikaci změní přiřazení okresů (CSV + scripts/gen-oblasti-migration.cjs), je potřeba
data sem znovu vytáhnout z vygenerovaného create_oblasti.sql a zpětně přepočítat štítky (nová migrace).
"""

import json
import re
from functools import lru_cache
from pathlib import Path

from lxml import html as lxml_html

# Projekt PASPORTY - jen tady má popis šablonu se souřadnicemi
REGION_PROJECT_IDS = {"5e551296-ba0b-413a-b80e-edaf59a6b1e8"}

# Štítek oblasti se pozná podle external_source/external_id - přežije i ruční přejmenování štítku
REGION_LABEL_SOURCE = "plane-oblasti"
OUTSIDE_REGION_KEY = "mimo"
REGION_LABELS = {
    "1": ("Oblast Sankot", "#2589DE"),
    "2": ("Oblast Mišík", "#F5B600"),
    "3": ("Oblast Pertl", "#8E24AA"),
    "4": ("Oblast Praha", "#A7ABB2"),  # Společná oblast = Hlavní město Praha
    OUTSIDE_REGION_KEY: ("Mimo oblasti", "#4B5563"),
}

_DATA_FILE = Path(__file__).resolve().parent / "data" / "oblasti.geojson"

# --------------------------------------------------------------- souřadnice z popisu

_NUM = r"-?\d{1,3}\.\d{3,}"
# "50.0875, 14.4214" | "50.0875;14.4214" | "50.0875 14.4214" | "50.0875N, 14.4214E" (Mapy.cz)
_PAIR_RE = re.compile(rf"(?<![\d.])({_NUM})\s*°?\s*([NS])?\s*(?:[,;]\s*|\s+)({_NUM})\s*°?\s*([EW])?(?![\d.])", re.I)
_LABELED_LINE_RE = re.compile(r"^\s*(?:sou[rř]adnice|gps)\b[^:]*:\s*(.*)$", re.I)
# Google Maps: pin (!3d…!4d…) má přednost před středem mapy (@…)
_GOOGLE_PIN_RE = re.compile(rf"!3d({_NUM})!4d({_NUM})")
_GOOGLE_QUERY_RE = re.compile(rf"[?&](?:q|query|ll|destination|center)=({_NUM})(?:,|%2C)\s*({_NUM})", re.I)
_GOOGLE_AT_RE = re.compile(rf"@({_NUM}),({_NUM})")
# Mapy.cz: x = lng, y = lat; nebo source=coor&id=lng,lat
_MAPY_XY_RE = re.compile(rf"[?&]x=({_NUM}).*?[?&]y=({_NUM})", re.I)
_MAPY_YX_RE = re.compile(rf"[?&]y=({_NUM}).*?[?&]x=({_NUM})", re.I)
_MAPY_COOR_RE = re.compile(rf"id=({_NUM})(?:,|%2C)({_NUM})", re.I)

_BLOCK_TAGS = {
    "p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "ul", "ol", "pre",
    "blockquote", "table", "tbody", "thead", "tr", "td", "th", "hr",
}


def _valid_point(lat, lng):
    """Platné WGS84; prohozené pořadí (lng, lat) v rozsahu ČR otočí."""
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


def _text_and_links(description_html):
    try:
        root = lxml_html.fromstring(description_html)
    except Exception:
        return [], []
    links = [a.get("href") or "" for a in root.iter("a")]
    for element in root.iter():
        if element.tag in _BLOCK_TAGS:
            element.text = "\n" + (element.text or "")
            element.tail = "\n" + (element.tail or "")
        elif element.tag == "br":
            element.tail = "\n" + (element.tail or "")
    lines = [" ".join(line.split()) for line in root.text_content().split("\n")]
    return [line for line in lines if line], links


def extract_coordinates(description_html):
    """
    GPS bod (lat, lng) z popisu issue, nebo None. Pořadí:
      1) řádek "souřadnice: …" (případně "GPS: …"),
      2) odkaz na Google Maps / Mapy.cz (v href i v textu),
      3) první dvojice desetinných čísel kdekoliv v textu (stejně jako n8n).
    Krátké odkazy (maps.app.goo.gl) souřadnice neobsahují, ty se nečtou.
    """
    if not description_html or not description_html.strip():
        return None
    lines, links = _text_and_links(description_html)

    for line in lines:
        match = _LABELED_LINE_RE.match(line)
        if match:
            point = _pair_from_text(match.group(1))
            if point:
                return point

    urls = links + [word for line in lines for word in line.split() if word.lower().startswith("http")]
    for url in urls:
        point = _point_from_url(url)
        if point:
            return point

    for line in lines:
        point = _pair_from_text(line)
        if point:
            return point
    return None


# ------------------------------------------------------------------ bod v polygonu


@lru_cache(maxsize=1)
def _regions():
    data = json.loads(_DATA_FILE.read_text(encoding="utf-8"))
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


def _polygon_contains(polygon, x, y):
    return _ring_contains(polygon[0], x, y) and not any(_ring_contains(hole, x, y) for hole in polygon[1:])


def region_key_for_point(lat, lng):
    """Klíč oblasti ("1"–"4") pro bod, nebo OUTSIDE_REGION_KEY, když neleží v žádné."""
    for key, polygons, (min_x, min_y, max_x, max_y) in _regions():
        if not (min_x <= lng <= max_x and min_y <= lat <= max_y):
            continue
        if any(_polygon_contains(polygon, lng, lat) for polygon in polygons):
            return key
    return OUTSIDE_REGION_KEY


# ------------------------------------------------------------------- štítky v DB


def get_or_create_region_label(project_id, workspace_id, region_key):
    """Štítek oblasti v projektu; když existuje ručně založený se stejným názvem, převezme ho."""
    from django.db import IntegrityError, transaction

    from plane.db.models import Label

    name, color = REGION_LABELS[region_key]
    label = Label.objects.filter(
        project_id=project_id, external_source=REGION_LABEL_SOURCE, external_id=region_key
    ).first()
    if label:
        return label
    label = Label.objects.filter(project_id=project_id, name__iexact=name).first()
    if label:
        label.external_source, label.external_id = REGION_LABEL_SOURCE, region_key
        label.save(update_fields=["external_source", "external_id"])
        return label
    try:
        with transaction.atomic():
            return Label.objects.create(
                project_id=project_id,
                workspace_id=workspace_id,
                name=name,
                color=color,
                external_source=REGION_LABEL_SOURCE,
                external_id=region_key,
            )
    except IntegrityError:
        return Label.objects.filter(project_id=project_id, name__iexact=name).first()


def requested_labels_on_create(issue, requested_label_ids):
    """
    Pro serializery při vytvoření issue: Issue.save() už mohl přidat štítek oblasti (souřadnice
    v popisu). Vrátí jen štítky z požadavku, které issue ještě nemá - bez duplicit (např. kopie
    issue). Když požadavek sám obsahuje štítek oblasti, má ruční volba přednost a automaticky
    přidaný jiný štítek oblasti se odebere.
    """
    from plane.db.models import IssueLabel, Label

    requested = list(dict.fromkeys(str(label_id) for label_id in requested_label_ids or []))
    if not requested:
        return requested
    current = {str(label_id) for label_id in IssueLabel.objects.filter(issue_id=issue.id).values_list("label_id", flat=True)}
    if not current:
        return requested
    region_ids = {
        str(label_id)
        for label_id in Label.objects.filter(project_id=issue.project_id, external_source=REGION_LABEL_SOURCE).values_list(
            "id", flat=True
        )
    }
    if region_ids & set(requested):
        auto_added = (current & region_ids) - set(requested)
        if auto_added:
            IssueLabel.objects.filter(issue_id=issue.id, label_id__in=auto_added).delete()
            current -= auto_added
    return [label_id for label_id in requested if label_id not in current]


def sync_region_label(issue, region_key, actor_id=None, log_activity=True):
    """
    Nastaví issue právě jeden štítek oblasti (ostatní štítky nechá) a zapíše změnu do historie.
    U nového issue log_activity=False - záznam by se v historii objevil před "vytvořeno".
    """
    from django.utils import timezone

    from plane.db.models import IssueActivity, IssueLabel, Label

    label = get_or_create_region_label(issue.project_id, issue.workspace_id, region_key)
    if label is None:
        return
    region_label_ids = set(
        Label.objects.filter(project_id=issue.project_id, external_source=REGION_LABEL_SOURCE).values_list(
            "id", flat=True
        )
    )
    current = list(IssueLabel.objects.filter(issue_id=issue.id, label_id__in=region_label_ids).select_related("label"))
    to_remove = [issue_label for issue_label in current if issue_label.label_id != label.id]
    has_target = any(issue_label.label_id == label.id for issue_label in current)

    activities = []
    epoch = timezone.now().timestamp()
    if to_remove:
        IssueLabel.objects.filter(id__in=[issue_label.id for issue_label in to_remove]).delete()
        for issue_label in to_remove:
            activities.append(
                IssueActivity(
                    issue_id=issue.id,
                    project_id=issue.project_id,
                    workspace_id=issue.workspace_id,
                    actor_id=actor_id,
                    verb="updated",
                    field="labels",
                    comment="removed label ",
                    old_value=issue_label.label.name,
                    new_value="",
                    old_identifier=issue_label.label_id,
                    new_identifier=None,
                    epoch=epoch,
                )
            )
    if not has_target:
        IssueLabel.objects.create(
            issue_id=issue.id, label=label, project_id=issue.project_id, workspace_id=issue.workspace_id
        )
        activities.append(
            IssueActivity(
                issue_id=issue.id,
                project_id=issue.project_id,
                workspace_id=issue.workspace_id,
                actor_id=actor_id,
                verb="updated",
                field="labels",
                comment="added label ",
                old_value="",
                new_value=label.name,
                old_identifier=None,
                new_identifier=label.id,
                epoch=epoch,
            )
        )
    if activities and log_activity:
        IssueActivity.objects.bulk_create(activities)
