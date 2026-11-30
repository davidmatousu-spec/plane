import pytest

from plane.db.models import Issue, IssueActivity, IssueLabel, Label, Project, State, Workspace
from plane.utils.oblasti import REGION_LABEL_SOURCE, get_or_create_region_label, requested_labels_on_create

P = '<p class="editor-paragraph-block">'
PRAHA = "50.0875, 14.4214"
BRNO = "49.1951, 16.6068"


def _description(coordinates):
    return f"{P}<strong>klient:</strong> Test</p>{P}<strong>souřadnice</strong>: {coordinates}</p>"


@pytest.fixture
def workspace(create_user):
    return Workspace.objects.create(name="Test Workspace", slug="test-workspace-oblasti", owner=create_user)


@pytest.fixture
def project(workspace, create_user, monkeypatch):
    project = Project.objects.create(name="PASPORTY", identifier="TO", workspace=workspace, created_by=create_user)
    # pravidlo platí jen pro projekt PASPORTY - v testu za něj vydáme testovací projekt
    monkeypatch.setattr("plane.db.models.issue.REGION_PROJECT_IDS", {str(project.id)})
    return project


@pytest.fixture
def state(project):
    return State.objects.create(name="LEAD", project=project, group="backlog", default=True)


@pytest.fixture
def make_issue(workspace, project, state, create_user):
    def _make(**kwargs):
        return Issue.objects.create(
            name="Test Issue", workspace=workspace, project=project, state=state, created_by=create_user, **kwargs
        )

    return _make


def _region_label_names(issue):
    return sorted(
        IssueLabel.objects.filter(issue=issue, label__external_source=REGION_LABEL_SOURCE).values_list(
            "label__name", flat=True
        )
    )


@pytest.mark.unit
class TestIssueRegionLabel:
    """Štítek oblasti podle souřadnic v popisu"""

    @pytest.mark.django_db
    def test_new_issue_with_coordinates_gets_region_label(self, make_issue):
        issue = make_issue(description_html=_description(PRAHA))
        assert _region_label_names(issue) == ["Oblast Praha"]

    @pytest.mark.django_db
    def test_changed_coordinates_switch_label(self, make_issue):
        issue = make_issue(description_html=_description(PRAHA))

        issue.description_html = _description(BRNO)
        issue.save()

        assert _region_label_names(issue) == ["Oblast Pertl"]

    @pytest.mark.django_db
    def test_manual_label_change_survives_unrelated_description_edit(self, make_issue, project, workspace):
        issue = make_issue(description_html=_description(PRAHA))
        # ručně v UI: Oblast Praha -> Oblast Sankot
        sankot = get_or_create_region_label(project.id, workspace.id, "1")
        IssueLabel.objects.filter(issue=issue).delete()
        IssueLabel.objects.create(issue=issue, label=sankot, project=project)

        # úprava jiné části popisu, souřadnice stejné
        issue.description_html = f"{P}poznámka</p>" + _description(PRAHA)
        issue.save()

        assert _region_label_names(issue) == ["Oblast Sankot"]

    @pytest.mark.django_db
    def test_other_labels_are_kept(self, make_issue, project):
        issue = make_issue(description_html=_description(PRAHA))
        other = Label.objects.create(project=project, name="Chybí kontakt", color="#ff0000")
        IssueLabel.objects.create(issue=issue, label=other, project=project)

        issue.description_html = _description(BRNO)
        issue.save()

        names = sorted(IssueLabel.objects.filter(issue=issue).values_list("label__name", flat=True))
        assert names == ["Chybí kontakt", "Oblast Pertl"]

    @pytest.mark.django_db
    def test_removed_coordinates_keep_label(self, make_issue):
        issue = make_issue(description_html=_description(PRAHA))

        issue.description_html = f"{P}bez souřadnic</p>"
        issue.save()

        assert _region_label_names(issue) == ["Oblast Praha"]

    @pytest.mark.django_db
    def test_no_coordinates_no_label(self, make_issue):
        issue = make_issue(description_html=f"{P}klient: Test</p>")
        assert _region_label_names(issue) == []

    @pytest.mark.django_db
    def test_history_only_for_updates_not_for_new_issue(self, make_issue):
        issue = make_issue(description_html=_description(PRAHA))
        assert not IssueActivity.objects.filter(issue=issue, field="labels").exists()

        issue.description_html = _description(BRNO)
        issue.save()

        comments = sorted(IssueActivity.objects.filter(issue=issue, field="labels").values_list("comment", "new_value"))
        assert comments == [("added label ", "Oblast Pertl"), ("removed label ", "")]

    @pytest.mark.django_db
    def test_create_with_same_region_label_requested_adds_no_duplicate(self, make_issue):
        # kopie issue: popis i štítky se pošlou znovu
        issue = make_issue(description_html=_description(PRAHA))
        praha_id = str(IssueLabel.objects.get(issue=issue).label_id)

        assert requested_labels_on_create(issue, [praha_id]) == []

    @pytest.mark.django_db
    def test_create_with_other_region_label_requested_manual_choice_wins(self, make_issue, project, workspace):
        sankot = get_or_create_region_label(project.id, workspace.id, "1")
        issue = make_issue(description_html=_description(PRAHA))

        to_add = requested_labels_on_create(issue, [str(sankot.id)])

        assert to_add == [str(sankot.id)]
        assert _region_label_names(issue) == []  # automatická "Oblast Praha" odebrána

    @pytest.mark.django_db
    def test_existing_manual_label_with_same_name_is_adopted(self, make_issue, project):
        manual = Label.objects.create(project=project, name="Oblast Praha", color="#123456")

        issue = make_issue(description_html=_description(PRAHA))

        manual.refresh_from_db()
        assert manual.external_source == REGION_LABEL_SOURCE
        assert list(IssueLabel.objects.filter(issue=issue).values_list("label_id", flat=True)) == [manual.id]
