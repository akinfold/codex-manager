import re

from django import forms
from django.utils.text import slugify

from .models import Project
from .notes_policy import valid_folder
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
        required=False, max_length=240, label="Obsidian project folder",
        help_text="Enter a path relative to the vault, such as Projects/Example.",
    )
    notes_access = forms.ChoiceField(
        choices=Project.NotesAccess, initial=Project.NotesAccess.NONE, label="Knowledge access",
    )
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


def _notes_path(value):
    if value and not valid_folder(value):
        raise forms.ValidationError("Enter a valid folder path relative to the vault, without hidden or empty segments.")
    return value


class NotesPolicyForm(forms.Form):
    folder = forms.CharField(required=False, max_length=240, strip=False, label="Project folder")
    access = forms.ChoiceField(
        choices=[("", "Choose access"), *Project.NotesAccess.choices],
        label="Project folder access",
        help_text="Choose access explicitly, including when changing the project folder.",
    )
    references = forms.CharField(
        required=False, max_length=2410, strip=False, label="Read-only references",
        help_text="One vault-relative folder per line. Each appears under references/ using its folder name.",
        widget=forms.Textarea(attrs={"rows": 4}),
    )
    full_vault = forms.BooleanField(
        required=False, label="Allow read-only access to the full vault",
    )

    def clean_folder(self):
        return _notes_path(self.cleaned_data["folder"])

    def clean_references(self):
        paths = []
        names = set()
        for line in self.cleaned_data["references"].splitlines():
            if not line.strip():
                continue
            path = _notes_path(line)
            name = path.rsplit("/", 1)[-1].casefold()
            if name in names:
                raise forms.ValidationError("Reference folder names must be unique, ignoring case.")
            names.add(name)
            paths.append(path)
            if len(paths) > 10:
                raise forms.ValidationError("Enter no more than 10 reference folders.")
        return paths

    def clean(self):
        data = super().clean()
        folder = data.get("folder")
        access = data.get("access")
        if access in {Project.NotesAccess.READ, Project.NotesAccess.WRITE} and folder == "":
            self.add_error("folder", "Enter a project folder for this access level.")
        elif access == Project.NotesAccess.NONE and folder:
            self.add_error("folder", "Clear the project folder when choosing no access.")
        return data
