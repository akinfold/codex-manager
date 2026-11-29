from django import forms
from django.utils.text import slugify

from .models import Project
from .notes_policy import valid_folder
from .system_helper import SLUG_PATTERN

class NewProjectForm(forms.Form):
    name = forms.CharField(max_length=100, widget=forms.TextInput(attrs={"autofocus": True}))
    slug = forms.RegexField(
        SLUG_PATTERN, required=False, max_length=48, label="Project path",
        help_text="Use lowercase letters, numbers, and hyphens. Leave blank to use the project name.",
        error_messages={"invalid": "Enter a path with lowercase letters, numbers, and hyphens."},
    )
    github_repositories = forms.MultipleChoiceField(
        required=False, label="GitHub repositories",
        help_text="Select up to 20 repositories to clone after project setup.",
    )
    notes_folder = forms.CharField(
        required=False, max_length=240, label="Obsidian project folder",
        help_text="Enter a path relative to the vault, such as Projects/Example.",
    )
    notes_access = forms.ChoiceField(
        choices=Project.NotesAccess, initial=Project.NotesAccess.NONE, label="Knowledge access",
    )
    idempotency_key = forms.UUIDField(widget=forms.HiddenInput)

    def __init__(self, *args, repositories=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.repositories = {str(repo["id"]): repo for repo in repositories}
        self.fields["github_repositories"].choices = [
            (identifier, repo["full_name"] + (" (private)" if repo["private"] else ""))
            for identifier, repo in self.repositories.items()
        ]

    def clean_github_repositories(self):
        selected = list(dict.fromkeys(self.cleaned_data["github_repositories"]))
        if len(selected) > 20:
            raise forms.ValidationError("Select up to 20 repositories.")
        return [self.repositories[identifier] for identifier in selected]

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


class SecretGrantForm(forms.Form):
    name = forms.RegexField(r"\A[A-Z][A-Z0-9_]{0,63}\Z", label="Secret name")
    value = forms.CharField(
        max_length=4096, strip=False, label="Secret value",
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )
    task = forms.ModelChoiceField(queryset=None, empty_label="Select a task")
    environment = forms.ChoiceField(choices=(), label="Target environment")
    minutes = forms.TypedChoiceField(
        coerce=int, label="Expires in", choices=[(1, "1 minute"), (5, "5 minutes"), (15, "15 minutes")],
    )

    def __init__(self, *args, jobs, targets, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["task"].queryset = jobs
        self.fields["task"].label_from_instance = lambda job: f"Secret diagnostic · {job.id}"
        self.fields["environment"].choices = [("", "Select an environment"), *targets]
