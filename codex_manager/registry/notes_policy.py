def no_access():
    return {"folder": "", "access": "none", "references": [], "full_vault": False}


def grants_access(policy):
    return bool(policy["access"] != "none" or policy["references"] or policy["full_vault"])


def valid_folder(folder):
    return (
        isinstance(folder, str)
        and 0 < len(folder) <= 240
        and folder.strip() == folder
        and all(character.isprintable() for character in folder)
        and "\\" not in folder
        and all(part and not part.startswith(".") and part.strip() == part for part in folder.split("/"))
    )


def valid_policy(policy):
    if not isinstance(policy, dict) or policy.keys() != no_access().keys():
        return False
    folder = policy["folder"]
    access = policy["access"]
    references = policy["references"]
    if not (access in ("none", "read", "write") and type(policy["full_vault"]) is bool):
        return False
    if not (folder == "" if access == "none" else valid_folder(folder)):
        return False
    if not isinstance(references, list) or len(references) > 10 or not all(map(valid_folder, references)):
        return False
    aliases = {reference.rsplit("/", 1)[-1].casefold() for reference in references}
    return len(aliases) == len(references)


def requested_access(project):
    return {
        "folder": project.notes_folder,
        "access": project.notes_access,
        "references": project.notes_references,
        "full_vault": project.notes_full_vault,
    }
