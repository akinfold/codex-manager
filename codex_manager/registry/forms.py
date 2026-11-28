import re

from django import forms
from django.utils.text import slugify

from .models import Project
from .system_helper import SLUG_PATTERN

REPOSITORY_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}")


class NewProjectForm(forms.Form):
    name = forms.CharField(max_length=100, widget=forms.TextInput(attrs={"autofocus": True}))
    slug = forms.RegexField(
        SLUG_PATTERN, required=False, max_length=48, label="Project path",
        help_text="Use lowercase letters, numbers, and hyphens. Leave blank to use the project name.",
        error_messages={"invalid": "Enter a path with lowercase letters, numbers, and hyphens."},
    )
    github_repositories = forms.CharField(
        required=False, max_length=3000, label="GitHub repositories",
        help_text="Enter one owner/repository per line. The project saves your selection for later.",
        widget=forms.Textarea(attrs={"rows": 3, "placeholder": "example-org/example-repo"}),
    )
    notes_folder = forms.CharField(
        required=False, max_length=240, label="Obsidian folder",
        help_text="Enter a path relative to the vault, such as Projects/Example.",
    )
    notes_access = forms.ChoiceField(choices=Project.NotesAccess, initial=Project.NotesAccess.NONE)
    idempotency_key = forms.UUIDField(widget=forms.HiddenInput)

    def clean_github_repositories(self):
        repositories = {}
        for line in self.cleaned_data["github_repositories"].splitlines():
            value = line.strip()
            if not value:
                continue
            if not REPOSITORY_PATTERN.fullmatch(value) or value.split("/")[1] in {".", ".."}:
                raise forms.ValidationError("Enter each repository as owner/repository.")
            repositories.setdefault(value.lower(), value)
        return list(repositories.values())

    def clean_notes_folder(self):
        folder = self.cleaned_data["notes_folder"]
        if folder and (
            any(part in {"", ".", ".."} for part in folder.split("/"))
            or any(ord(char) < 32 or ord(char) == 127 or char in "\\:" for char in folder)
        ):
            raise forms.ValidationError("Enter a folder path relative to the vault.")
        return folder

    def clean(self):
        data = super().clean()
        if data.get("name") and data.get("slug") == "":
            slug = slugify(data["name"]).replace("_", "-")[:48].strip("-")
            if SLUG_PATTERN.fullmatch(slug):
                data["slug"] = slug
            else:
                self.add_error("slug", "Enter a project path.")
        if data.get("notes_access") in {Project.NotesAccess.READ, Project.NotesAccess.WRITE}:
            if data.get("notes_folder") == "":
                self.add_error("notes_folder", "Enter the folder for this access selection.")
        elif data.get("notes_access") == Project.NotesAccess.NONE and data.get("notes_folder"):
            self.add_error("notes_access", "Choose an access level or clear the folder.")
        return data
