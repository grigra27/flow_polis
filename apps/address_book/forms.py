from django import forms
from django.core.validators import validate_email
from django.forms import inlineformset_factory
from apps.insurers.models import Branch, Insurer
from . import directions as lines
from .contact_profile import (
    ALLIANCE,
    NO_INSURER,
    comment_text,
    normalize_comment,
    is_alliance,
    job_text,
    serves_all,
)
from .directory import KINDS, digits
from .models import Contact, Channel


class CommentField(forms.CharField):
    def to_python(self, value):
        return normalize_comment(super().to_python(value))


class ContactForm(forms.ModelForm):
    name = forms.CharField(label="Имя или название", max_length=300)
    kind = forms.ChoiceField(
        label="Тип",
        choices=[(k, v) for k, v in KINDS.items() if k not in ("insurer", "branch")],
    )
    note = CommentField(
        label="Комментарий", required=False, widget=forms.Textarea(attrs={"rows": 3})
    )
    insurer = forms.ChoiceField(label="Организация", required=False)
    position = forms.CharField(label="Должность и функции", required=False)
    directions = forms.MultipleChoiceField(
        label="Направления",
        choices=lines.CHOICES,
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )
    branches = forms.MultipleChoiceField(
        label="Обслуживаемые филиалы",
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )

    class Meta:
        model = Contact
        # The composite controls above are applied only when explicitly changed.
        fields = ["name", "kind", "private"]
        labels = {
            "private": "Скрыть от обычных сотрудников",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        card = self.instance
        companies = [
            ("none", NO_INSURER),
            ("alliance", ALLIANCE),
            *((str(i.pk), str(i)) for i in Insurer.objects.all()),
        ]
        if not card.pk:
            companies.insert(0, ("", "Выберите организацию"))
        self.fields["insurer"].choices = companies
        self.split_companies = {str(pk) for pk in lines.split_ids()}
        if self.split_companies:
            self.initial["directions"] = card.directions or []
        else:
            self.fields.pop("directions")
        self.fields["branches"].choices = [
            ("all", "Все филиалы"),
            *((str(b.pk), str(b)) for b in Branch.objects.all()),
        ]
        self.initial["note"] = comment_text(card)
        self.initial["position"] = job_text(card)
        if card.pk:
            self.initial["insurer"] = (
                str(card.insurer_id)
                if card.insurer_id
                else ("alliance" if is_alliance(card, card.channels.all()) else "none")
            )
            self.initial["branches"] = (
                ["all"]
                if serves_all(card)
                else [str(b.pk) for b in card.branches.all()]
            )

    @property
    def show_directions(self):
        return str(self["insurer"].value()) in self.split_companies

    def clean_directions(self):
        values = self.cleaned_data["directions"]
        return [code for code, _ in lines.CHOICES if code in values]

    def clean_insurer(self):
        value = self.cleaned_data["insurer"]
        if self.instance.pk and not value and self.add_prefix("insurer") in self.data:
            raise forms.ValidationError("Выберите организацию или «Без страховщика».")
        return value

    def clean_branches(self):
        values = self.cleaned_data["branches"]
        if "all" in values and len(values) > 1:
            raise forms.ValidationError("Выберите все филиалы или отметьте отдельные.")
        return values

    def save(self, commit=True):
        card = self.instance
        if "insurer" in self.changed_data or not card.pk:
            choice = self.cleaned_data["insurer"]
            if choice in ("alliance", "none"):
                card.insurer = None
                card.organization = ALLIANCE if choice == "alliance" else NO_INSURER
            elif choice:
                card.insurer_id = int(choice)
        if str(card.insurer_id) in self.split_companies:
            card.directions = self.cleaned_data["directions"]
        else:
            card.directions = []
        if "note" in self.changed_data and self.add_prefix("note") in self.data:
            card.note = self.cleaned_data["note"]
            card.topics = ""
        if "position" in self.changed_data and self.add_prefix("position") in self.data:
            card.position = self.cleaned_data["position"]
            card.department = ""
            card.roles = []
        if "branches" in self.changed_data:
            card.territories = [
                t for t in card.territories if t.strip().casefold() != "all"
            ]
            if "all" in self.cleaned_data["branches"]:
                card.territories.append("all")
        return super().save(commit=commit)

    def _save_m2m(self):
        super()._save_m2m()
        if "branches" in self.changed_data:
            values = self.cleaned_data["branches"]
            self.instance.branches.set([] if "all" in values else values)


class ChannelForm(forms.ModelForm):
    archive = forms.BooleanField(label="Больше не использовать", required=False)
    kind = forms.ChoiceField(
        label="Способ",
        initial="email",
        choices=[("email", "Почта"), ("phone", "Телефон")],
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.instance.pk or self.instance.status == "review":
            self.fields.pop("archive")
        if self.instance.pk and self.instance.status == "review":
            self.fields["activate"] = forms.BooleanField(
                label="Использовать", required=False
            )

    def has_changed(self):
        if not self.instance.pk and self.empty_permitted:
            return bool(set(self.changed_data) - {"kind"})
        return super().has_changed()

    def save(self, commit=True):
        self.instance.status = (
            "archived" if self.cleaned_data.get("archive") else "active"
        )
        return super().save(commit=commit)

    class Meta:
        model = Channel
        fields = ["kind", "value", "extension", "label", "private"]
        labels = {
            "value": "Телефон или почта",
            "extension": "Добавочный",
            "label": "Подпись",
            "private": "Скрыть от обычных сотрудников",
        }
        widgets = {k: forms.TextInput for k in ["value", "extension", "label"]}

    def clean(self):
        d = super().clean()
        value = d.get("value", "")
        if "activate" in self.fields and not d.get("activate"):
            if self.has_changed():
                raise forms.ValidationError(
                    "Чтобы сохранить изменения, отметьте «Использовать»."
                )
            return d
        if d.get("archive"):
            return d
        if d.get("kind") == "email":
            validate_email(value)
            if d.get("extension"):
                self.add_error("extension", "Только для телефона.")
        elif not digits(value):
            self.add_error("value", "Укажите номер.")
        return d


Channels = inlineformset_factory(
    Contact,
    Channel,
    form=ChannelForm,
    extra=3,
    can_delete=False,
    min_num=1,
    validate_min=True,
    max_num=60,
    validate_max=True,
)
