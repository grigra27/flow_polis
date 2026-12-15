from django import forms

from .models import Policy
from .property_kinds import PropertyKind, seized_defaults

from apps.core.file_validators import FileUploadValidator


class AcceptUploadForm(forms.Form):
    accept_file = forms.FileField(
        label="Файл акцепта",
        help_text="Загрузите распоряжение на страхование в формате .xls или .xlsx.",
    )

    def clean_accept_file(self):
        uploaded_file = self.cleaned_data["accept_file"]
        extension = FileUploadValidator.get_extension(uploaded_file.name)
        if extension not in {"xls", "xlsx"}:
            raise forms.ValidationError("Поддерживаются только файлы .xls и .xlsx.")

        is_valid, error, _ = FileUploadValidator.validate_file(uploaded_file)
        if not is_valid:
            raise forms.ValidationError(error)
        return uploaded_file


class PolicyForm(forms.ModelForm):
    class Meta:
        model = Policy
        fields = "__all__"

    class Media:
        js = ("policies/js/property_kind.js?v=1",)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        field = self.fields.get("property_kind")
        if field is None:
            return
        field.required = False
        self.initial.setdefault("property_kind", field.initial)
        kind = self.initial["property_kind"]
        if self.is_bound and not field.disabled:
            kind = self.data.get(self.add_prefix("property_kind")) or kind
        if kind == PropertyKind.SEIZED:
            self.fields["client"].label = "Клиент для учёта"
        if self.instance._state.adding and not field.disabled:
            field.choices = [
                (value, label)
                for value, label in field.choices
                if value != PropertyKind.UNKNOWN
            ]
            defaults = seized_defaults()
            if defaults:
                field.widget.attrs.update(
                    {
                        "data-seized-client": defaults["client"],
                        "data-seized-policyholder": defaults["policyholder"],
                        "data-seized-insurance-type": defaults["insurance_type"],
                    }
                )

    def clean_property_kind(self):
        return self.cleaned_data["property_kind"] or self.initial["property_kind"]
