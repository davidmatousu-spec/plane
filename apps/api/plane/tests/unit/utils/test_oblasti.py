import pytest

from plane.utils.oblasti import OUTSIDE_REGION_KEY, REGION_LABELS, extract_coordinates, region_key_for_point

P = '<p class="editor-paragraph-block">'

SANKOT, MISIK, PERTL, PRAHA = "1", "2", "3", "4"


def _description(*lines):
    return "".join(f"{P}{line}</p>" for line in lines)


@pytest.mark.unit
class TestRegionForPoint:
    """Zařazení bodu do obchodní oblasti (stejné polygony jako mapa v pasport-web)"""

    @pytest.mark.parametrize(
        "lat, lng, expected",
        [
            (50.0875, 14.4214, PRAHA),  # Praha, Staroměstské nám.
            (48.9745, 14.4743, SANKOT),  # České Budějovice
            (49.9638, 14.0720, SANKOT),  # Beroun
            (49.7478, 13.3776, MISIK),  # Plzeň-město
            (50.7663, 15.0543, MISIK),  # Liberec
            (50.1470, 14.1029, MISIK),  # Kladno
            (49.1951, 16.6068, PERTL),  # Brno
            (49.8209, 18.2625, PERTL),  # Ostrava
            (48.2082, 16.3738, OUTSIDE_REGION_KEY),  # Vídeň
            (51.0504, 13.7373, OUTSIDE_REGION_KEY),  # Drážďany
        ],
    )
    def test_known_places(self, lat, lng, expected):
        assert region_key_for_point(lat, lng) == expected

    def test_every_region_has_a_label(self):
        for key in (SANKOT, MISIK, PERTL, PRAHA, OUTSIDE_REGION_KEY):
            name, color = REGION_LABELS[key]
            assert name and color.startswith("#")


@pytest.mark.unit
class TestExtractCoordinates:
    """Souřadnice z popisu issue"""

    def test_template_coordinates_line(self):
        html = _description("<strong>souřadnice</strong>: 50.1234567, 14.1234567")
        assert extract_coordinates(html) == (50.123457, 14.123457)

    def test_labeled_line_wins_over_other_numbers(self):
        html = _description("plocha 120.500, 3.250 m2", "<strong>souřadnice:</strong> 49.1951, 16.6068")
        assert extract_coordinates(html) == (49.1951, 16.6068)

    def test_google_maps_links(self):
        for url, expected in [
            ("https://www.google.com/maps?q=50.047544871052715,14.991015881502934", (50.047545, 14.991016)),
            ("https://www.google.com/maps/place/X/@50.0875,14.4214,17z/data=!3m1!4b1!4m6!3m5!1s0x0:0x0!8m2!3d50.08801!4d14.42123", (50.08801, 14.42123)),
            ("https://www.google.com/maps/@49.1951,16.6068,15z", (49.1951, 16.6068)),
        ]:
            html = _description(f'<strong>odkaz na google maps:</strong> <a href="{url}">mapa</a>')
            assert extract_coordinates(html) == expected, url

    def test_mapy_cz_links(self):
        html = _description('<a href="https://mapy.cz/zakladni?x=14.4214&amp;y=50.0875&amp;z=17">mapy</a>')
        assert extract_coordinates(html) == (50.0875, 14.4214)
        # bod (id=lng,lat) má přednost před středem mapy s málo desetinnými místy
        html = _description("https://mapy.cz/zakladni?source=coor&id=16.6068%2C49.1951&x=16.6&y=49.2&z=10")
        assert extract_coordinates(html) == (49.1951, 16.6068)

    def test_mapy_cz_copy_format_and_swapped_order(self):
        assert extract_coordinates(_description("souřadnice: 50.0875014N, 14.4213917E")) == (50.087501, 14.421392)
        # prohozené pořadí (lng, lat) v rozsahu ČR se otočí
        assert extract_coordinates(_description("souřadnice: 14.4214, 50.0875")) == (50.0875, 14.4214)

    def test_no_or_invalid_coordinates(self):
        assert extract_coordinates(None) is None
        assert extract_coordinates("") is None
        assert extract_coordinates(_description("souřadnice:")) is None
        assert extract_coordinates(_description("odkaz na google maps: https://maps.app.goo.gl/AbC123")) is None
        # překlep "6949.515…" se nesmí přečíst jako "949.515" ani jinak odhadnout
        assert extract_coordinates(_description("souřadnice: 6949.51514171878, 15.2568656680928")) is None
        # čísla s málo desetinnými místy nejsou souřadnice (čas, plocha…)
        assert extract_coordinates(_description("schůzka 14.30, 15.00")) is None

    def test_malformed_html_never_raises(self):
        for html in ["<p>souřadnice: 50.1, ", "<table><tr><td>50.0875, 14.4214", "\x00", "<!-- x -->"]:
            extract_coordinates(html)
