from django import forms
from django.core.validators import validate_email
from django.forms import inlineformset_factory
from .directory import KINDS, STATES, digits
from .models import Contact, Channel

statuses = [(k, v) for k, v in STATES.items() if k != "flow"]


class TextList(forms.CharField):
    def prepare_value(self, value):
        return "\n".join(value) if isinstance(value, list) else value

    def to_python(self, value):
        return [v.strip() for v in (value or "").splitlines() if v.strip()]


class ContactForm(forms.ModelForm):
    name = forms.CharField(label="Имя или название", max_length=300)
    kind = forms.ChoiceField(
        label="Тип",
        choices=[(k, v) for k, v in KINDS.items() if k not in ("insurer", "branch")],
    )
    status = forms.ChoiceField(
        label="Статус контакта", choices=[s for s in statuses if s[0] != "archived"]
    )
    roles = TextList(
        label="Роли · по одной в строке",
        required=False,
        widget=forms.Textarea(attrs={"rows": 2}),
    )
    territories = TextList(
        label="Территории · по одной в строке",
        required=False,
        widget=forms.Textarea(attrs={"rows": 2}),
    )

    class Meta:
        model = Contact
        fields = [
            "name",
            "kind",
            "insurer",
            "organization",
            "branch",
            "department",
            "position",
            "workplace",
            "branches",
            "territories",
            "roles",
            "topics",
            "note",
            "status",
            "private",
        ]
        labels = {
            "insurer": "Страховщик",
            "organization": "Другая организация",
            "branch": "Свой филиал лизинга",
            "department": "Подразделение",
            "position": "Должность",
            "workplace": "Работает в",
            "branches": "Обслуживает · филиалы сделки",
            "topics": "По каким вопросам",
            "note": "Общая рабочая заметка",
            "private": "Только ответственным",
        }
        widgets = {
            k: forms.TextInput
            for k in [
                "organization",
                "department",
                "position",
                "workplace",
                "topics",
                "note",
            ]
        }

    def clean(self):
        d = super().clean()
        if not any(d.get(k) for k in ("organization", "branch", "insurer")):
            raise forms.ValidationError("Укажите организацию.")
        if not d.get("department") and not d.get("position"):
            raise forms.ValidationError("Укажите подразделение или должность.")
        if not d.get("topics"):
            self.add_error("topics", "Укажите круг вопросов.")
        return d


class ChannelForm(forms.ModelForm):
    status = forms.ChoiceField(label="Статус", initial="review", choices=statuses)
    kind = forms.ChoiceField(
        label="Способ",
        initial="email",
        choices=[("email", "Почта"), ("phone", "Телефон")],
    )

    def has_changed(self):
        if (
            not self.instance.pk
            and self.empty_permitted
            and not self.initial.get("value")
        ):
            return bool(set(self.changed_data) - {"kind", "status"})
        return super().has_changed()

    class Meta:
        model = Channel
        fields = ["kind", "value", "extension", "label", "status", "private"]
        labels = {
            "value": "Телефон или почта",
            "extension": "Добавочный",
            "label": "Подпись",
            "private": "Закрытый",
        }
        widgets = {k: forms.TextInput for k in ["value", "extension", "label"]}

    def clean(self):
        d = super().clean()
        value = d.get("value", "")
        if d.get("status") == "archived":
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
