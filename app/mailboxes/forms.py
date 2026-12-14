from django import forms

from core.models import Workgroup
from residents.models import Resident

from . import access
from .models import Mailbox


class MailboxForm(forms.ModelForm):
    class Meta:
        model = Mailbox
        fields = ["address", "name", "workgroups"]
        labels = {"address": "Adresse", "name": "Afsendernavn", "workgroups": "Embedsgrupper"}
        help_texts = {
            "name": "Navnet foran adressen i webmail, fx “Indstillingen – GAHK”.",
            "workgroups": "Medlemmer af disse embedsgrupper på månedens liste kan åbne postkassen. Kan være tom.",
        }
        widgets = {"workgroups": forms.CheckboxSelectMultiple}

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.fields["workgroups"].queryset = Workgroup.objects.order_by("name")  # type: ignore[attr-defined]
        if self.instance.pk:
            # The address is the mailbox at the provider; a different one is a different mailbox.
            self.fields["address"].disabled = True

    def clean_address(self) -> str:
        address = str(self.cleaned_data["address"]).strip().lower()
        if access.is_excluded(address):
            raise forms.ValidationError("Den adresse må ikke styres herfra.")
        return address


class AssignmentForm(forms.Form):
    account = forms.ModelChoiceField(
        label="Person",
        queryset=Resident.objects.filter(is_active=True).order_by("first_name", "last_name"),
    )
    reason = forms.CharField(label="Begrundelse", max_length=200)
    ends_on = forms.DateField(
        label="Sidste dag",
        required=False,
        help_text="Tom: indtil den afsluttes.",
        widget=forms.DateInput(attrs={"type": "date"}),
    )
