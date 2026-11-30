# Python import
from uuid import uuid4

import re
from django.utils.html import strip_tags


# Django imports
from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction, connection
from django.utils import timezone
from django.db.models import Q
from django import apps

# Module imports
from plane.utils.html_processor import strip_tags
from plane.db.mixins import SoftDeletionManager
from plane.utils.exception_logger import log_exception
from .project import ProjectBaseModel
from plane.utils.uuid import convert_uuid_to_integer
from plane.utils.time_estimate import parse_phase_hours, postproduction_cost_from_hours
from plane.utils.issue_dates import is_invoice_state_name, local_today
from plane.utils.oblasti import REGION_PROJECT_IDS, extract_coordinates, region_key_for_point, sync_region_label
from .description import Description
from plane.db.mixins import ChangeTrackerMixin
from .state import StateGroup


# Dílčí nákladová pole. budget_complete ("Náklady celkem") je jejich automatický součet.
COST_FIELDS = (
    "cost_order_calling",
    "cost_business",
    "cost_data_capture",
    "cost_transport",  # Doprava + ubytování (obchod)
    "cost_transport_data_capture",  # Doprava + ubytování (náběr dat)
    "cost_postproduction",
    "cost_administration",
)

# Částky, které se automaticky doplní, když se issue označí jako "Závazně objednáno"
# (a pole je prázdné).
ORDER_CALLING_DEFAULT_AMOUNT = 1200  # Navolání zakázky
ADMINISTRATION_DEFAULT_AMOUNT = 1300  # Administrativa
FIRMLY_ORDERED_DEFAULTS = {
    "cost_order_calling": ORDER_CALLING_DEFAULT_AMOUNT,
    "cost_administration": ADMINISTRATION_DEFAULT_AMOUNT,
}

# field -> text do aktivity (historie issue). Změny těchto polí zapisuje Issue.save(),
# standardní Plane activity task je nezná.
ACTIVITY_FIELD_LABELS = {
    "cost_order_calling": "updated navolání zakázky to",
    "cost_business": "updated obchodní činnost to",
    "cost_data_capture": "updated náběr dat to",
    "cost_transport": "updated doprava + ubytování (obchod) to",
    "cost_transport_data_capture": "updated doprava + ubytování (náběr dat) to",
    "cost_postproduction": "updated postprodukce to",
    "cost_administration": "updated administrativa to",
    "firmly_ordered_at": "updated datum závazné objednávky to",
    "invoice_date": "updated datum fakturace (DUZP) to",
    "budget_complete": "updated budget complete to",
    "scanner": "updated the scanner to",
}


def get_default_properties():
    return {
        "assignee": True,
        "start_date": True,
        "due_date": True,
        "labels": True,
        "budget": True,
        "key": True,
        "priority": True,
        "state": True,
        "sub_issue_count": True,
        "link": True,
        "attachment_count": True,
        "estimate": True,
        "created_on": True,
        "updated_on": True,
        "contact_person": True,
        "dealer": True,
        "scanner": True,
        "firmly_ordered_at": True,
        "invoice_date": True,
        "budget_complete": True,
        "cost_business": True,
        "cost_data_capture": True,
        "cost_transport": True,
        "cost_postproduction": True,
        "cost_order_calling": True,
        "cost_transport_data_capture": True,
        "cost_administration": True,
    }


def get_default_filters():
    return {
        "priority": None,
        "state": None,
        "state_group": None,
        "assignees": None,
        "created_by": None,
        "labels": None,
        "budget": True,
        "start_date": None,
        "target_date": None,
        "subscriber": None,
        "contact_person": None,
        "budget_complete": None,
        "cost_business": None,
        "cost_data_capture": None,
        "cost_transport": None,
        "cost_postproduction": None,
        "cost_order_calling": None,
        "cost_transport_data_capture": None,
        "cost_administration": None,
    }


def get_default_display_filters():
    return {
        "group_by": None,
        "order_by": "-created_at",
        "type": None,
        "sub_issue": True,
        "show_empty_groups": True,
        "layout": "list",
        "calendar_date_range": "",
    }


def get_default_display_properties():
    return {
        "assignee": True,
        "attachment_count": True,
        "created_on": True,
        "due_date": True,
        "estimate": True,
        "key": True,
        "labels": True,
        "budget": True,
        "link": True,
        "priority": True,
        "start_date": True,
        "state": True,
        "sub_issue_count": True,
        "updated_on": True,
        "contact_person": True,
        "dealer": True,
        "scanner": True,
        "firmly_ordered_at": True,
        "invoice_date": True,
        "budget_complete": True,
        "cost_business": True,
        "cost_data_capture": True,
        "cost_transport": True,
        "cost_postproduction": True,
        "cost_order_calling": True,
        "cost_transport_data_capture": True,
        "cost_administration": True,
    }


# TODO: Handle identifiers for Bulk Inserts - nk
class IssueManager(SoftDeletionManager):
    def get_queryset(self):
        return (
            super()
            .get_queryset()
            .exclude(state__group=StateGroup.TRIAGE.value)
            .exclude(archived_at__isnull=False)
            .exclude(project__archived_at__isnull=False)
            .exclude(is_draft=True)
        )


class Issue(ProjectBaseModel):
    PRIORITY_CHOICES = (
        ("urgent", "Urgent"),
        ("high", "High"),
        ("medium", "Medium"),
        ("low", "Low"),
        ("none", "None"),
    )
    parent = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="parent_issue",
    )
    state = models.ForeignKey(
        "db.State",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="state_issue",
    )
    point = models.IntegerField(validators=[MinValueValidator(0), MaxValueValidator(12)], null=True, blank=True)
    estimate_point = models.ForeignKey(
        "db.EstimatePoint",
        on_delete=models.SET_NULL,
        related_name="issue_estimates",
        null=True,
        blank=True,
    )
    name = models.CharField(max_length=255, verbose_name="Issue Name")
    description = models.JSONField(blank=True, default=dict)
    description_html = models.TextField(blank=True, default="<p></p>")
    description_stripped = models.TextField(blank=True, null=True)
    description_binary = models.BinaryField(null=True)
    priority = models.CharField(
        max_length=30,
        choices=PRIORITY_CHOICES,
        verbose_name="Issue Priority",
        default="none",
    )
    start_date = models.DateField(null=True, blank=True)
    target_date = models.DateField(null=True, blank=True)
    dealer = models.CharField(max_length=255, null=True, blank=True)
    # Skenovač - křestní jména oddělená čárkou ("Adam, Jirka"), stejně jako dealer
    scanner = models.CharField(max_length=255, null=True, blank=True)
    dealer_paid = models.BooleanField(default=False)
    firmly_ordered = models.BooleanField(default=False)
    # Datum závazné objednávky - doplní se při zaškrtnutí "Závazně objednáno", smaže při odškrtnutí
    firmly_ordered_at = models.DateField(null=True, blank=True)
    # Datum fakturace (DUZP) - ručně, nebo automaticky při přesunu do INVOICE_STATE_NAME
    invoice_date = models.DateField(null=True, blank=True)
    assignees = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        blank=True,
        related_name="assignee",
        through="IssueAssignee",
        through_fields=("issue", "assignee"),
    )
    sequence_id = models.IntegerField(default=1, verbose_name="Issue Sequence ID")
    labels = models.ManyToManyField("db.Label", blank=True, related_name="labels", through="IssueLabel")
    budget = models.IntegerField(null=True, blank=True)
    # "Náklady celkem" – dopočítává se automaticky jako součet COST_FIELDS v save()
    budget_complete = models.BigIntegerField(null=True, blank=True)
    # Dílčí náklady (viditelné jen pro vybrané uživatele, stejně jako budget_complete)
    cost_business = models.BigIntegerField(null=True, blank=True)
    cost_data_capture = models.BigIntegerField(null=True, blank=True)
    cost_transport = models.BigIntegerField(null=True, blank=True)
    cost_postproduction = models.BigIntegerField(null=True, blank=True)
    cost_order_calling = models.BigIntegerField(null=True, blank=True)
    cost_transport_data_capture = models.BigIntegerField(null=True, blank=True)
    # Administrativa - bude se doplňovat automaticky (částka a spouštěč zatím neznámé)
    cost_administration = models.BigIntegerField(null=True, blank=True)
    sort_order = models.FloatField(default=65535)
    completed_at = models.DateTimeField(null=True)
    archived_at = models.DateField(null=True)
    is_draft = models.BooleanField(default=False)
    external_source = models.CharField(max_length=255, null=True, blank=True)
    external_id = models.CharField(max_length=255, blank=True, null=True)
    contact_person = models.CharField(max_length=255, null=True, blank=True) 
    type = models.ForeignKey(
        "db.IssueType",
        on_delete=models.SET_NULL,
        related_name="issue_type",
        null=True,
        blank=True,
    )

    issue_objects = IssueManager()

    class Meta:
        verbose_name = "Issue"
        verbose_name_plural = "Issues"
        db_table = "issues"
        ordering = ("-created_at",)

    def save(self, *args, **kwargs):
        # ==============================================================================
        # 🤖 CUSTOM LOGIKA
        # ==============================================================================
        
        # 1. AUTOMATIZACE PRO CONTACT PERSON (Zůstává)
        if self.description_html:
            try:
                from django.utils.html import strip_tags
                import re
                from django.apps import apps
                from django.utils import timezone

                clean_text = strip_tags(self.description_html)
                
                # Hledáme vzor pro Contact Person
                pattern_cp = r"(?i)jméno, příjmení, pozice:\s*(.*?)(?=telefon|e-mail|$)"
                match_cp = re.search(pattern_cp, clean_text, re.IGNORECASE | re.DOTALL)
                
                if match_cp:
                    extracted_name = match_cp.group(1).strip()[:255]
                    # Pokud se hodnota liší, aktualizujeme a logujeme
                    if extracted_name and extracted_name != self.contact_person:
                        old_cp_value = self.contact_person
                        self.contact_person = extracted_name
                        
                        try:
                            IssueActivity = apps.get_model("db", "IssueActivity")
                            IssueActivity.objects.create(
                                issue_id=self.id,
                                project_id=self.project_id,
                                workspace_id=self.workspace_id,
                                comment="updated the contact person to",
                                verb="updated",
                                field="contact_person",
                                old_value=old_cp_value,
                                new_value=extracted_name,
                                actor_id=self.updated_by_id,
                                epoch=timezone.now().timestamp()
                            )
                        except Exception:
                            pass
            except Exception:
                pass

        # 2. HISTORIE PRO DEALER (Pouze sledování změny, bez parsování)
        if not self._state.adding:
            try:
                # Načteme starou verzi z DB
                old_instance = Issue.objects.get(pk=self.pk)
                
                # Pokud se dealer změnil (ručně v UI), zapíšeme aktivitu
                if old_instance.dealer != self.dealer:
                    from django.apps import apps
                    from django.utils import timezone
                    
                    IssueActivity = apps.get_model("db", "IssueActivity")
                    IssueActivity.objects.create(
                        issue_id=self.id,
                        project_id=self.project_id,
                        workspace_id=self.workspace_id,
                        comment="updated the dealer to",
                        verb="updated",
                        field="dealer",
                        old_value=old_instance.dealer,
                        new_value=self.dealer,
                        actor_id=self.updated_by_id,
                        epoch=timezone.now().timestamp()
                    )
            except Exception:
                pass
        # 3. NÁKLADY CELKEM = automatický součet dílčích nákladů
        #
        # Pravidla (záměrně konzervativní, aby se neztratila historická data):
        #  - je vyplněné aspoň jedno dílčí pole -> budget_complete = jejich součet
        #  - rozpad byl vyplněný a teď je celý smazaný -> budget_complete = NULL
        #  - rozpad nikdy nebyl vyplněný (historická zakázka) -> hodnotu NEMĚNÍME
        try:
            old_cost_instance = None if self._state.adding else Issue.objects.get(pk=self.pk)
        except Exception:
            old_cost_instance = None

        # Závazně objednáno -> automaticky doplnit "Navolání zakázky" a "Administrativa"
        # (FIRMLY_ORDERED_DEFAULTS). Jen při přepnutí na TRUE (nebo vytvoření rovnou jako
        # TRUE) a jen když je pole prázdné - ručně zadanou nebo později smazanou hodnotu
        # nepřepisujeme.
        became_firmly_ordered = self.firmly_ordered and (
            self._state.adding
            or (old_cost_instance is not None and not old_cost_instance.firmly_ordered)
        )
        auto_filled_fields = set()
        if became_firmly_ordered:
            for field, amount in FIRMLY_ORDERED_DEFAULTS.items():
                if getattr(self, field) is None:
                    setattr(self, field, amount)
                    auto_filled_fields.add(field)

        # Datum závazné objednávky: zaškrtnutí -> dnešní datum (když je prázdné, jinak ruční
        # hodnotu necháme), odškrtnutí -> smazat. Ručně se dá upravit kdykoliv.
        became_not_firmly_ordered = (
            not self.firmly_ordered and old_cost_instance is not None and old_cost_instance.firmly_ordered
        )
        if became_firmly_ordered and self.firmly_ordered_at is None:
            self.firmly_ordered_at = local_today()
            auto_filled_fields.add("firmly_ordered_at")
        elif became_not_firmly_ordered and self.firmly_ordered_at is not None:
            self.firmly_ordered_at = None
            auto_filled_fields.add("firmly_ordered_at")

        # Datum fakturace (DUZP): přesun do sloupce "Odevzdáno, čekáme na zaplacení" (nebo
        # vytvoření rovnou v něm) -> dnešní datum, jen když je pole prázdné. Odchod ze
        # sloupce datum nemaže.
        entered_new_state = self.state_id is not None and (
            self._state.adding
            or (old_cost_instance is not None and old_cost_instance.state_id != self.state_id)
        )
        if entered_new_state and self.invoice_date is None:
            try:
                in_invoice_state = is_invoice_state_name(self.state.name)
            except Exception:
                in_invoice_state = False
            if in_invoice_state:
                self.invoice_date = local_today()
                auto_filled_fields.add("invoice_date")

        # Postprodukce = hodiny z řádku "postprodukce" tabulky "Časová náročnost" v popisu
        # × POSTPRODUCTION_HOURLY_RATE. Přepočítá se jen když se ty hodiny změnily (nebo
        # u nového issue) - úprava jiné části popisu ani ruční zadání částky do pole ji
        # jinak nepřepíše. Smazání hodin částku nemaže.
        if self._state.adding or old_cost_instance is not None:
            old_description = old_cost_instance.description_html if old_cost_instance is not None else None
            if self.description_html != old_description:
                new_hours = parse_phase_hours(self.description_html, "postprodukce")
                old_hours = parse_phase_hours(old_description, "postprodukce")
                if new_hours is not None and new_hours != old_hours:
                    self.cost_postproduction = postproduction_cost_from_hours(new_hours)
                    auto_filled_fields.add("cost_postproduction")

        cost_values = [getattr(self, field, None) for field in COST_FIELDS]
        has_breakdown = any(value is not None for value in cost_values)
        had_breakdown = old_cost_instance is not None and any(
            getattr(old_cost_instance, field, None) is not None for field in COST_FIELDS
        )

        if has_breakdown:
            self.budget_complete = sum(value for value in cost_values if value is not None)
        elif had_breakdown:
            self.budget_complete = None

        # Když volající omezil zápis přes update_fields, musíme si tam dopočítaný
        # součet přidat, jinak by se do DB neuložil.
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            update_fields = set(update_fields) | auto_filled_fields
            if update_fields & set(COST_FIELDS):
                update_fields.add("budget_complete")
            kwargs["update_fields"] = update_fields

        # --- SLEDOVÁNÍ ZMĚN (náklady + skenovač) ---
        # Jeden SELECT pro všechna pole (dřív byl jeden dotaz na pole).
        if old_cost_instance is not None:
            try:
                from crum import get_current_user
                from django.apps import apps
                from django.utils import timezone

                # Autor změny = kdo právě ukládá. self.updated_by nastaví BaseModel.save()
                # až po tomhle bloku, takže by tu byl ještě PŘEDCHOZÍ editor.
                current_user = get_current_user()
                actor_id = (
                    current_user.id
                    if current_user is not None and not current_user.is_anonymous
                    else self.updated_by_id
                )

                IssueActivity = apps.get_model("db", "IssueActivity")
                for field, comment in ACTIVITY_FIELD_LABELS.items():
                    old_value = getattr(old_cost_instance, field)
                    new_value = getattr(self, field)
                    if old_value == new_value:
                        continue
                    IssueActivity.objects.create(
                        issue_id=self.id,
                        project_id=self.project_id,
                        workspace_id=self.workspace_id,
                        comment=comment,
                        verb="updated",
                        field=field,
                        old_value=old_value,
                        new_value=new_value,
                        actor_id=actor_id,
                        epoch=timezone.now().timestamp()
                    )
            except Exception:
                pass

        # Oblast (štítek "Oblast Sankot/Mišík/Pertl/Praha", "Mimo oblasti") z GPS souřadnic
        # nebo odkazu na mapu v popisu - jen projekt PASPORTY. Přepočítá se jen u nového
        # issue nebo když se bod v popisu změní, ruční úprava štítku jinak vydrží. Smazání
        # souřadnic štítek nemaže. Štítek se zapisuje až po uložení issue (potřebuje jeho id).
        pending_region_key = None
        region_on_create = self._state.adding
        try:
            if str(self.project_id) in REGION_PROJECT_IDS and (self._state.adding or old_cost_instance is not None):
                old_region_description = old_cost_instance.description_html if old_cost_instance is not None else None
                if self.description_html != old_region_description:
                    new_point = extract_coordinates(self.description_html)
                    if new_point is not None and new_point != extract_coordinates(old_region_description):
                        pending_region_key = region_key_for_point(*new_point)
        except Exception as e:
            log_exception(e)

        # ==============================================================================
        # STANDARDNÍ PLANE LOGIKA
        # ==============================================================================
        if self.state is None:
            try:
                from plane.db.models import State
                default_state = State.objects.filter(
                    ~models.Q(is_triage=True), project=self.project, default=True
                ).first()
                if default_state is None:
                    random_state = State.objects.filter(~models.Q(is_triage=True), project=self.project).first()
                    self.state = random_state
                else:
                    self.state = default_state
            except ImportError:
                pass
        else:
            try:
                from plane.db.models import State
                if self.state.group == "completed":
                    self.completed_at = timezone.now()
                else:
                    self.completed_at = None
            except ImportError:
                pass

        if self._state.adding:
            with transaction.atomic():
                lock_key = convert_uuid_to_integer(self.project.id)
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_xact_lock(%s)", [lock_key])

                last_sequence = IssueSequence.objects.filter(project=self.project).aggregate(
                    largest=models.Max("sequence")
                )["largest"]
                self.sequence_id = last_sequence + 1 if last_sequence else 1
                
                self.description_stripped = (
                    None
                    if (self.description_html == "" or self.description_html is None)
                    else strip_tags(self.description_html)
                )
                largest_sort_order = Issue.objects.filter(project=self.project, state=self.state).aggregate(
                    largest=models.Max("sort_order")
                )["largest"]
                if largest_sort_order is not None:
                    self.sort_order = largest_sort_order + 10000

                super(Issue, self).save(*args, **kwargs)
                IssueSequence.objects.create(issue=self, sequence=self.sequence_id, project=self.project)
        else:
            self.description_stripped = (
                None
                if (self.description_html == "" or self.description_html is None)
                else strip_tags(self.description_html)
            )
            super(Issue, self).save(*args, **kwargs)

        if pending_region_key is not None:
            # Chyba štítku nesmí shodit uložení issue (popis už je uložený)
            try:
                from crum import get_current_user

                current_user = get_current_user()
                actor_id = (
                    current_user.id
                    if current_user is not None and not current_user.is_anonymous
                    else self.updated_by_id or self.created_by_id
                )
                sync_region_label(self, pending_region_key, actor_id=actor_id, log_activity=not region_on_create)
            except Exception as e:
                log_exception(e)


class IssueBlocker(ProjectBaseModel):
    block = models.ForeignKey(Issue, related_name="blocker_issues", on_delete=models.CASCADE)
    blocked_by = models.ForeignKey(Issue, related_name="blocked_issues", on_delete=models.CASCADE)

    class Meta:
        verbose_name = "Issue Blocker"
        verbose_name_plural = "Issue Blockers"
        db_table = "issue_blockers"
        ordering = ("-created_at",)

    def __str__(self):
        return f"{self.block.name} {self.blocked_by.name}"


class IssueRelationChoices(models.TextChoices):
    DUPLICATE = "duplicate", "Duplicate"
    RELATES_TO = "relates_to", "Relates To"
    BLOCKED_BY = "blocked_by", "Blocked By"
    START_BEFORE = "start_before", "Start Before"
    FINISH_BEFORE = "finish_before", "Finish Before"
    IMPLEMENTED_BY = "implemented_by", "Implemented By"


# Bidirectional relation pairs: (forward, reverse)
# Defined after class to avoid enum metaclass conflicts
IssueRelationChoices._RELATION_PAIRS = (
    ("blocked_by", "blocking"),
    ("relates_to", "relates_to"),  # symmetric
    ("duplicate", "duplicate"),  # symmetric
    ("start_before", "start_after"),
    ("finish_before", "finish_after"),
    ("implemented_by", "implements"),
)

# Generate reverse mapping from pairs
IssueRelationChoices._REVERSE_MAPPING = {forward: reverse for forward, reverse in IssueRelationChoices._RELATION_PAIRS}


class IssueRelation(ProjectBaseModel):
    issue = models.ForeignKey(Issue, related_name="issue_relation", on_delete=models.CASCADE)
    related_issue = models.ForeignKey(Issue, related_name="issue_related", on_delete=models.CASCADE)
    relation_type = models.CharField(
        max_length=20,
        verbose_name="Issue Relation Type",
        default=IssueRelationChoices.BLOCKED_BY,
    )

    class Meta:
        unique_together = ["issue", "related_issue", "deleted_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["issue", "related_issue"],
                condition=Q(deleted_at__isnull=True),
                name="issue_relation_unique_issue_related_issue_when_deleted_at_null",
            )
        ]
        verbose_name = "Issue Relation"
        verbose_name_plural = "Issue Relations"
        db_table = "issue_relations"
        ordering = ("-created_at",)

    def __str__(self):
        return f"{self.issue.name} {self.related_issue.name}"


class IssueMention(ProjectBaseModel):
    issue = models.ForeignKey(Issue, on_delete=models.CASCADE, related_name="issue_mention")
    mention = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="issue_mention")

    class Meta:
        unique_together = ["issue", "mention", "deleted_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["issue", "mention"],
                condition=Q(deleted_at__isnull=True),
                name="issue_mention_unique_issue_mention_when_deleted_at_null",
            )
        ]
        verbose_name = "Issue Mention"
        verbose_name_plural = "Issue Mentions"
        db_table = "issue_mentions"
        ordering = ("-created_at",)

    def __str__(self):
        return f"{self.issue.name} {self.mention.email}"


class IssueAssignee(ProjectBaseModel):
    issue = models.ForeignKey(Issue, on_delete=models.CASCADE, related_name="issue_assignee")
    assignee = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="issue_assignee",
    )

    class Meta:
        unique_together = ["issue", "assignee", "deleted_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["issue", "assignee"],
                condition=Q(deleted_at__isnull=True),
                name="issue_assignee_unique_issue_assignee_when_deleted_at_null",
            )
        ]
        verbose_name = "Issue Assignee"
        verbose_name_plural = "Issue Assignees"
        db_table = "issue_assignees"
        ordering = ("-created_at",)

    def __str__(self):
        return f"{self.issue.name} {self.assignee.email}"


class IssueLink(ProjectBaseModel):
    title = models.CharField(max_length=255, null=True, blank=True)
    url = models.TextField()
    issue = models.ForeignKey("db.Issue", on_delete=models.CASCADE, related_name="issue_link")
    metadata = models.JSONField(default=dict)

    class Meta:
        verbose_name = "Issue Link"
        verbose_name_plural = "Issue Links"
        db_table = "issue_links"
        ordering = ("-created_at",)

    def __str__(self):
        return f"{self.issue.name} {self.url}"


def get_upload_path(instance, filename):
    return f"{instance.workspace.id}/{uuid4().hex}-{filename}"


def file_size(value):
    # File limit check is only for cloud hosted
    if value.size > settings.FILE_SIZE_LIMIT:
        raise ValidationError("File too large. Size should not exceed 5 MB.")


class IssueAttachment(ProjectBaseModel):
    attributes = models.JSONField(default=dict)
    asset = models.FileField(upload_to=get_upload_path, validators=[file_size])
    issue = models.ForeignKey("db.Issue", on_delete=models.CASCADE, related_name="issue_attachment")
    external_source = models.CharField(max_length=255, null=True, blank=True)
    external_id = models.CharField(max_length=255, blank=True, null=True)

    class Meta:
        verbose_name = "Issue Attachment"
        verbose_name_plural = "Issue Attachments"
        db_table = "issue_attachments"
        ordering = ("-created_at",)

    def __str__(self):
        return f"{self.issue.name} {self.asset}"


class IssueActivity(ProjectBaseModel):
    issue = models.ForeignKey(Issue, on_delete=models.DO_NOTHING, null=True, related_name="issue_activity")
    verb = models.CharField(max_length=255, verbose_name="Action", default="created")
    field = models.CharField(max_length=255, verbose_name="Field Name", blank=True, null=True)
    old_value = models.TextField(verbose_name="Old Value", blank=True, null=True)
    new_value = models.TextField(verbose_name="New Value", blank=True, null=True)

    comment = models.TextField(verbose_name="Comment", blank=True)
    attachments = ArrayField(models.URLField(), size=10, blank=True, default=list)
    issue_comment = models.ForeignKey(
        "db.IssueComment",
        on_delete=models.DO_NOTHING,
        related_name="issue_comment",
        null=True,
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="issue_activities",
    )
    old_identifier = models.UUIDField(null=True)
    new_identifier = models.UUIDField(null=True)
    epoch = models.FloatField(null=True)

    class Meta:
        verbose_name = "Issue Activity"
        verbose_name_plural = "Issue Activities"
        db_table = "issue_activities"
        ordering = ("-created_at",)

    def __str__(self):
        """Return issue of the comment"""
        return str(self.issue)


class IssueComment(ChangeTrackerMixin, ProjectBaseModel):
    comment_stripped = models.TextField(verbose_name="Comment", blank=True)
    comment_json = models.JSONField(blank=True, default=dict)
    comment_html = models.TextField(blank=True, default="<p></p>")
    description = models.OneToOneField(
        "db.Description", on_delete=models.CASCADE, related_name="issue_comment_description", null=True
    )
    attachments = ArrayField(models.URLField(), size=10, blank=True, default=list)
    issue = models.ForeignKey(Issue, on_delete=models.CASCADE, related_name="issue_comments")
    # System can also create comment
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="comments",
        null=True,
    )
    access = models.CharField(
        choices=(("INTERNAL", "INTERNAL"), ("EXTERNAL", "EXTERNAL")),
        default="INTERNAL",
        max_length=100,
    )
    external_source = models.CharField(max_length=255, null=True, blank=True)
    external_id = models.CharField(max_length=255, blank=True, null=True)
    edited_at = models.DateTimeField(null=True, blank=True)
    parent = models.ForeignKey(
        "self", on_delete=models.CASCADE, null=True, blank=True, related_name="parent_issue_comment"
    )

    TRACKED_FIELDS = ["comment_stripped", "comment_json", "comment_html"]

    def save(self, *args, **kwargs):
        """
        Custom save method for IssueComment that manages the associated Description model.

        This method handles creation and updates of both the comment and its description in a
        single atomic transaction to ensure data consistency.
        """

        self.comment_stripped = strip_tags(self.comment_html) if self.comment_html != "" else ""
        is_creating = self._state.adding

        # Prepare description defaults
        description_defaults = {
            "workspace_id": self.workspace_id,
            "project_id": self.project_id,
            "created_by_id": self.created_by_id,
            "updated_by_id": self.updated_by_id,
            "description_stripped": self.comment_stripped,
            "description_json": self.comment_json,
            "description_html": self.comment_html,
        }

        with transaction.atomic():
            super(IssueComment, self).save(*args, **kwargs)

            if is_creating or not self.description_id:
                # Create new description for new comment
                description = Description.objects.create(**description_defaults)
                self.description_id = description.id
                super(IssueComment, self).save(update_fields=["description_id"])
            else:
                field_mapping = {
                    "comment_html": "description_html",
                    "comment_stripped": "description_stripped",
                    "comment_json": "description_json",
                }

                # Use _changes_on_save which is captured by ChangeTrackerMixin.save()
                # before the tracked fields are reset
                changed_fields = {
                    desc_field: getattr(self, comment_field)
                    for comment_field, desc_field in field_mapping.items()
                    if comment_field in self._changes_on_save
                }

                # Update description only if comment fields changed
                if changed_fields and self.description_id:
                    Description.objects.filter(pk=self.description_id).update(
                        **changed_fields, updated_by_id=self.updated_by_id, updated_at=self.updated_at
                    )

    class Meta:
        verbose_name = "Issue Comment"
        verbose_name_plural = "Issue Comments"
        db_table = "issue_comments"
        ordering = ("-created_at",)

    def __str__(self):
        """Return issue of the comment"""
        return str(self.issue)


class IssueLabel(ProjectBaseModel):
    issue = models.ForeignKey("db.Issue", on_delete=models.CASCADE, related_name="label_issue")
    label = models.ForeignKey("db.Label", on_delete=models.CASCADE, related_name="label_issue")

    class Meta:
        verbose_name = "Issue Label"
        verbose_name_plural = "Issue Labels"
        db_table = "issue_labels"
        ordering = ("-created_at",)

    def __str__(self):
        return f"{self.issue.name} {self.label.name}"


class IssueSequence(ProjectBaseModel):
    issue = models.ForeignKey(
        Issue,
        on_delete=models.SET_NULL,
        related_name="issue_sequence",
        null=True,  # This is set to null because we want to keep the sequence even if the issue is deleted
    )
    sequence = models.PositiveBigIntegerField(default=1, db_index=True)
    deleted = models.BooleanField(default=False)

    class Meta:
        verbose_name = "Issue Sequence"
        verbose_name_plural = "Issue Sequences"
        db_table = "issue_sequences"
        ordering = ("-created_at",)


class IssueSubscriber(ProjectBaseModel):
    issue = models.ForeignKey(Issue, on_delete=models.CASCADE, related_name="issue_subscribers")
    subscriber = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="issue_subscribers",
    )

    class Meta:
        unique_together = ["issue", "subscriber", "deleted_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["issue", "subscriber"],
                condition=models.Q(deleted_at__isnull=True),
                name="issue_subscriber_unique_issue_subscriber_when_deleted_at_null",
            )
        ]
        verbose_name = "Issue Subscriber"
        verbose_name_plural = "Issue Subscribers"
        db_table = "issue_subscribers"
        ordering = ("-created_at",)

    def __str__(self):
        return f"{self.issue.name} {self.subscriber.email}"


class IssueReaction(ProjectBaseModel):
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="issue_reactions",
    )
    issue = models.ForeignKey(Issue, on_delete=models.CASCADE, related_name="issue_reactions")
    reaction = models.TextField()

    class Meta:
        unique_together = ["issue", "actor", "reaction", "deleted_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["issue", "actor", "reaction"],
                condition=models.Q(deleted_at__isnull=True),
                name="issue_reaction_unique_issue_actor_reaction_when_deleted_at_null",
            )
        ]
        verbose_name = "Issue Reaction"
        verbose_name_plural = "Issue Reactions"
        db_table = "issue_reactions"
        ordering = ("-created_at",)

    def __str__(self):
        return f"{self.issue.name} {self.actor.email}"


class CommentReaction(ProjectBaseModel):
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="comment_reactions",
    )
    comment = models.ForeignKey(IssueComment, on_delete=models.CASCADE, related_name="comment_reactions")
    reaction = models.TextField()

    class Meta:
        unique_together = ["comment", "actor", "reaction", "deleted_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["comment", "actor", "reaction"],
                condition=models.Q(deleted_at__isnull=True),
                name="comment_reaction_unique_comment_actor_reaction_when_deleted_at_null",
            )
        ]
        verbose_name = "Comment Reaction"
        verbose_name_plural = "Comment Reactions"
        db_table = "comment_reactions"
        ordering = ("-created_at",)

    def __str__(self):
        return f"{self.issue.name} {self.actor.email}"


class IssueVote(ProjectBaseModel):
    issue = models.ForeignKey(Issue, on_delete=models.CASCADE, related_name="votes")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="votes")
    vote = models.IntegerField(choices=((-1, "DOWNVOTE"), (1, "UPVOTE")), default=1)

    class Meta:
        unique_together = ["issue", "actor", "deleted_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["issue", "actor"],
                condition=models.Q(deleted_at__isnull=True),
                name="issue_vote_unique_issue_actor_when_deleted_at_null",
            )
        ]
        verbose_name = "Issue Vote"
        verbose_name_plural = "Issue Votes"
        db_table = "issue_votes"
        ordering = ("-created_at",)

    def __str__(self):
        return f"{self.issue.name} {self.actor.email}"


class IssueVersion(ProjectBaseModel):
    PRIORITY_CHOICES = (
        ("urgent", "Urgent"),
        ("high", "High"),
        ("medium", "Medium"),
        ("low", "Low"),
        ("none", "None"),
    )

    parent = models.UUIDField(blank=True, null=True)
    state = models.UUIDField(blank=True, null=True)
    estimate_point = models.UUIDField(blank=True, null=True)
    name = models.CharField(max_length=255, verbose_name="Issue Name")
    priority = models.CharField(
        max_length=30,
        choices=PRIORITY_CHOICES,
        verbose_name="Issue Priority",
        default="none",
    )
    start_date = models.DateField(null=True, blank=True)
    target_date = models.DateField(null=True, blank=True)
    dealer = models.CharField(max_length=255, null=True, blank=True)
    # Skenovač - křestní jména oddělená čárkou ("Adam, Jirka"), stejně jako dealer
    scanner = models.CharField(max_length=255, null=True, blank=True)
    dealer_paid = models.BooleanField(default=False)
    firmly_ordered = models.BooleanField(default=False)
    # Datum závazné objednávky - doplní se při zaškrtnutí "Závazně objednáno", smaže při odškrtnutí
    firmly_ordered_at = models.DateField(null=True, blank=True)
    # Datum fakturace (DUZP) - ručně, nebo automaticky při přesunu do INVOICE_STATE_NAME
    invoice_date = models.DateField(null=True, blank=True)
    assignees = ArrayField(models.UUIDField(), blank=True, default=list)
    sequence_id = models.IntegerField(default=1, verbose_name="Issue Sequence ID")
    labels = ArrayField(models.UUIDField(), blank=True, default=list)
    sort_order = models.FloatField(default=65535)
    completed_at = models.DateTimeField(null=True)
    archived_at = models.DateField(null=True)
    is_draft = models.BooleanField(default=False)
    external_source = models.CharField(max_length=255, null=True, blank=True)
    external_id = models.CharField(max_length=255, blank=True, null=True)
    type = models.UUIDField(blank=True, null=True)
    cycle = models.UUIDField(null=True, blank=True)
    modules = ArrayField(models.UUIDField(), blank=True, default=list)
    properties = models.JSONField(default=dict)  # issue properties
    meta = models.JSONField(default=dict)  # issue meta
    contact_person = models.CharField(max_length=255, null=True, blank=True)
    budget_complete = models.BigIntegerField(null=True, blank=True)
    cost_business = models.BigIntegerField(null=True, blank=True)
    cost_data_capture = models.BigIntegerField(null=True, blank=True)
    cost_transport = models.BigIntegerField(null=True, blank=True)
    cost_postproduction = models.BigIntegerField(null=True, blank=True)
    cost_order_calling = models.BigIntegerField(null=True, blank=True)
    cost_transport_data_capture = models.BigIntegerField(null=True, blank=True)
    # Administrativa - bude se doplňovat automaticky (částka a spouštěč zatím neznámé)
    cost_administration = models.BigIntegerField(null=True, blank=True)
    last_saved_at = models.DateTimeField(default=timezone.now)

    issue = models.ForeignKey("db.Issue", on_delete=models.CASCADE, related_name="versions")
    activity = models.ForeignKey(
        "db.IssueActivity",
        on_delete=models.SET_NULL,
        null=True,
        related_name="versions",
    )
    owned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="issue_versions",
    )

    class Meta:
        verbose_name = "Issue Version"
        verbose_name_plural = "Issue Versions"
        db_table = "issue_versions"
        ordering = ("-created_at",)

    def __str__(self):
        return f"{self.name} <{self.project.name}>"

    @classmethod
    def log_issue_version(cls, issue, user):
        try:
            """
            Log the issue version
            """

            Module = apps.get_model("db.Module")
            CycleIssue = apps.get_model("db.CycleIssue")
            IssueAssignee = apps.get_model("db.IssueAssignee")
            IssueLabel = apps.get_model("db.IssueLabel")

            cycle_issue = CycleIssue.objects.filter(issue=issue).first()

            cls.objects.create(
                issue=issue,
                parent=issue.parent_id,
                state=issue.state_id,
                estimate_point=issue.estimate_point_id,
                name=issue.name,
                contact_person=issue.contact_person,
                budget_complete=issue.budget_complete,
                cost_business=issue.cost_business,
                cost_data_capture=issue.cost_data_capture,
                cost_transport=issue.cost_transport,
                cost_postproduction=issue.cost_postproduction,
                cost_order_calling=issue.cost_order_calling,
                cost_transport_data_capture=issue.cost_transport_data_capture,
                cost_administration=issue.cost_administration,
                firmly_ordered_at=issue.firmly_ordered_at,
                invoice_date=issue.invoice_date,
                priority=issue.priority,
                start_date=issue.start_date,
                target_date=issue.target_date,
                assignees=list(IssueAssignee.objects.filter(issue=issue).values_list("assignee_id", flat=True)),
                sequence_id=issue.sequence_id,
                labels=list(IssueLabel.objects.filter(issue=issue).values_list("label_id", flat=True)),
                sort_order=issue.sort_order,
                completed_at=issue.completed_at,
                archived_at=issue.archived_at,
                is_draft=issue.is_draft,
                external_source=issue.external_source,
                external_id=issue.external_id,
                type=issue.type_id,
                cycle=cycle_issue.cycle_id if cycle_issue else None,
                modules=list(Module.objects.filter(issue=issue).values_list("id", flat=True)),
                properties={},
                meta={},
                last_saved_at=timezone.now(),
                owned_by=user,
            )
            return True
        except Exception as e:
            log_exception(e)
            return False


class IssueDescriptionVersion(ProjectBaseModel):
    issue = models.ForeignKey("db.Issue", on_delete=models.CASCADE, related_name="description_versions")
    description_binary = models.BinaryField(null=True)
    description_html = models.TextField(blank=True, default="<p></p>")
    description_stripped = models.TextField(blank=True, null=True)
    description_json = models.JSONField(default=dict, blank=True)
    last_saved_at = models.DateTimeField(default=timezone.now)
    owned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="issue_description_versions",
    )

    class Meta:
        verbose_name = "Issue Description Version"
        verbose_name_plural = "Issue Description Versions"
        db_table = "issue_description_versions"

    @classmethod
    def log_issue_description_version(cls, issue, user):
        try:
            """
            Log the issue description version
            """
            cls.objects.create(
                workspace_id=issue.workspace_id,
                project_id=issue.project_id,
                created_by_id=issue.created_by_id,
                updated_by_id=issue.updated_by_id,
                owned_by_id=user,
                last_saved_at=timezone.now(),
                issue_id=issue.id,
                description_binary=issue.description_binary,
                description_html=issue.description_html,
                description_stripped=issue.description_stripped,
                description_json=issue.description,
            )
            return True
        except Exception as e:
            log_exception(e)
            return False
