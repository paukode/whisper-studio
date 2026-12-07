"""FastAPI HTTP handlers for /api/skills/* and /api/whisper-md/*.

Split out of server/skills.py so that module can stay the skill loader +
tool-execution core. These handlers register on the two routers defined in
skills.py (``router`` and ``whisper_md_router``) via decorator side-effects;
skills.py imports this module for those effects.

Skill state (``SKILLS``, ``SKILLS_DIR``, config) is reached through the ``_sk``
module alias rather than by-value imports: ``SKILLS`` is reassigned by the
create/update/delete/import handlers, and tests monkeypatch ``SKILLS_DIR`` /
``SKILLS_CONFIG_PATH`` on the module, so a by-value import would freeze a stale
reference and defeat those patches.
"""

import json
import logging
import os

from fastapi import File, Form, Request, UploadFile
from fastapi.responses import Response

import server.skills as _sk
from server import folder_skills
from server.skills import router, whisper_md_router

log = logging.getLogger("whisper-studio")


@router.get("")
async def skills_endpoint():
    cfg = _sk.load_skills_config()
    disabled = set(cfg.get("disabled", []))
    trusted = set(cfg.get("trusted", []))
    skills = [
        {
            "name": s["name"],
            "description": s["description"],
            "triggers": s["triggers"],
            "enabled": s["name"] not in disabled,
            "isFolder": bool(s.get("is_folder")),
            "hasScripts": bool(s.get("has_scripts")),
            "trusted": s["name"] in trusted,
            # Who may run it (server/skill_invoke.py): the / menu leaves out
            # a skill that is not user-invocable.
            "userInvocable": bool(s.get("user_invocable", True)),
            "modelInvocable": bool(s.get("model_invocable", True)),
        }
        for s in _sk.SKILLS.values()
    ]
    return {"skills": skills}


def _folder_skill_dir(name: str) -> str | None:
    """Return the on-disk realpath of a loaded folder skill, verified to sit
    inside SKILLS_DIR, or None if ``name`` is not a folder skill."""
    skill = _sk.SKILLS.get(name)
    if not skill or not skill.get("skill_dir"):
        return None
    root = os.path.realpath(_sk.SKILLS_DIR)
    real = os.path.realpath(skill["skill_dir"])
    if real == root or real.startswith(root + os.sep):
        return real
    return None


def _skill_md_in(skill_dir: str) -> str | None:
    for n in folder_skills.SKILL_MD_NAMES:
        p = os.path.join(skill_dir, n)
        if os.path.isfile(p):
            return p
    return None


@router.get("/{name}")
async def get_skill(name: str):
    skill = _sk.SKILLS.get(name)
    if not skill:
        return Response(
            content=json.dumps({"error": "Skill not found"}),
            status_code=404,
            media_type="application/json",
        )
    cfg = _sk.load_skills_config()
    disabled = cfg.get("disabled", [])
    # Folder skill: return the SKILL.md as read-only content plus its file tree.
    skill_dir = _folder_skill_dir(name)
    if skill_dir:
        file_content = ""
        md = _skill_md_in(skill_dir)
        if md:
            with open(md, errors="replace") as f:
                file_content = f.read()
        return {
            "name": name,
            "content": file_content,
            "enabled": name not in disabled,
            "description": skill.get("description", ""),
            "isFolder": True,
            "readOnly": True,
            "hasScripts": bool(skill.get("has_scripts")),
            "files": _list_asset_files(skill_dir),
            "trusted": name in cfg.get("trusted", []),
        }
    file_content = ""
    found = _sk._find_skill_file(name)
    if found:
        with open(os.path.join(_sk.SKILLS_DIR, found)) as f:
            file_content = f.read()
    return {
        "name": name,
        "content": file_content,
        "enabled": name not in disabled,
        "description": skill.get("description", ""),
        "isFolder": False,
    }


# Cap asset listing/serving so a huge bundled tree can't blow up the UI or memory.
_MAX_ASSET_FILES = 500
_MAX_ASSET_BYTES = 256 * 1024


def _list_asset_files(skill_dir: str) -> list[dict]:
    """Return a size-capped list of {path, size} for files under a folder skill,
    with POSIX-style relative paths. Skips dotfiles and unreadable entries."""
    out: list[dict] = []
    root = os.path.realpath(skill_dir)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for fn in sorted(filenames):
            if fn.startswith("."):
                continue
            full = os.path.join(dirpath, fn)
            try:
                size = os.path.getsize(full)
            except OSError:
                continue
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            out.append({"path": rel, "size": size})
            if len(out) >= _MAX_ASSET_FILES:
                return out
    return out


def _safe_asset_file(skill_dir: str, rel: str) -> str | None:
    """Resolve a relative asset path to an absolute file inside skill_dir, or
    None if it escapes the directory or is not a regular file."""
    rel = (rel or "").strip()
    if not rel:
        return None
    root = os.path.realpath(skill_dir)
    real = os.path.realpath(os.path.join(root, rel))
    if (real == root or real.startswith(root + os.sep)) and os.path.isfile(real):
        return real
    return None


@router.get("/{name}/files")
async def list_skill_files(name: str):
    skill_dir = _folder_skill_dir(name)
    if not skill_dir:
        return Response(
            content=json.dumps({"error": "Not a folder skill"}),
            status_code=404,
            media_type="application/json",
        )
    return {"name": name, "files": _list_asset_files(skill_dir)}


@router.get("/{name}/file")
async def read_skill_file(name: str, path: str):
    skill_dir = _folder_skill_dir(name)
    if not skill_dir:
        return Response(
            content=json.dumps({"error": "Not a folder skill"}),
            status_code=404,
            media_type="application/json",
        )
    real = _safe_asset_file(skill_dir, path)
    if not real:
        return Response(
            content=json.dumps({"error": "Invalid path"}),
            status_code=400,
            media_type="application/json",
        )
    try:
        with open(real, "rb") as f:
            raw = f.read(_MAX_ASSET_BYTES + 1)
    except OSError as e:
        return Response(
            content=json.dumps({"error": str(e)}), status_code=500, media_type="application/json"
        )
    truncated = len(raw) > _MAX_ASSET_BYTES
    raw = raw[:_MAX_ASSET_BYTES]
    try:
        content = raw.decode("utf-8")
        binary = False
    except UnicodeDecodeError:
        content = ""
        binary = True
    return {
        "name": name,
        "path": path,
        "content": content,
        "truncated": truncated,
        "binary": binary,
    }


def _json_error(msg: str, status: int):
    return Response(
        content=json.dumps({"error": msg}), status_code=status, media_type="application/json"
    )


@router.post("/import/preview")
async def import_preview(request: Request):
    """List the skills a git repo offers, without downloading their contents."""
    from server import skills_import

    body = await request.json()
    try:
        return skills_import.preview(body.get("url", ""))
    except skills_import.SkillImportError as e:
        return _json_error(str(e), 400)
    except Exception as e:
        log.warning("skill import preview failed: %s", e)
        return _json_error(f"preview failed: {e}", 500)


@router.post("/import")
async def import_skills_endpoint(request: Request):
    """Sparse-fetch selected skill folders from a git URL into /skills/ and
    hot-reload, no app restart. ``overwrite`` true replaces an installed skill
    of the same name; false (the default) reports it as a conflict."""
    from server import skills_import

    body = await request.json()
    overwrite = body.get("overwrite", False)
    if not isinstance(overwrite, bool):
        return _json_error("overwrite must be true or false", 400)
    try:
        result = skills_import.import_skills(
            body.get("url", ""),
            body.get("subpaths", []),
            overwrite,
        )
    except skills_import.SkillImportError as e:
        return _json_error(str(e), 400)
    except Exception as e:
        log.warning("skill import failed: %s", e)
        return _json_error(f"import failed: {e}", 500)
    _sk.SKILLS = _sk.load_skills()
    _sk.rebuild_tools()
    return result


async def _read_upload_tree(files: list[UploadFile]) -> list[tuple[str, bytes]]:
    """Read uploaded files into ``(relpath, bytes)`` pairs. The frontend sends
    each file's ``webkitRelativePath`` as the multipart filename, so the tree
    structure survives the upload. Enforce the file-count cap here too so a
    huge selection is rejected before we buffer it all."""
    from server import skills_import

    pairs: list[tuple[str, bytes]] = []
    for f in files or []:
        if len(pairs) > skills_import._MAX_UPLOAD_FILES:
            raise skills_import.SkillImportError(
                f"too many files (> {skills_import._MAX_UPLOAD_FILES})"
            )
        data = await f.read()
        pairs.append((f.filename or "", data))
    return pairs


@router.post("/import/local/preview")
async def import_local_preview(files: list[UploadFile] = File(...)):
    """List the skills an uploaded local folder offers (no git). Mirrors
    /import/preview so the dialog reuses the same select→import UX."""
    from server import skills_import

    try:
        tree = await _read_upload_tree(files)
        return skills_import.preview_local(tree)
    except skills_import.SkillImportError as e:
        return _json_error(str(e), 400)
    except Exception as e:
        log.warning("local skill import preview failed: %s", e)
        return _json_error(f"preview failed: {e}", 500)


@router.post("/import/local")
async def import_local_endpoint(
    files: list[UploadFile] = File(...),
    subpaths: str = Form("[]"),
    overwrite: str = Form("false"),
):
    """Copy selected skill folders from an uploaded local tree into /skills/ and
    hot-reload, no app restart. ``subpaths`` is a JSON array of the folders the
    user selected in the preview. ``overwrite`` "true" replaces an installed
    skill of the same name; "false" (the default) reports it as a conflict."""
    from server import skills_import

    try:
        selected = json.loads(subpaths) if subpaths else []
        if not isinstance(selected, list):
            raise ValueError("subpaths must be a JSON array")
    except (ValueError, TypeError):
        return _json_error("invalid subpaths (expected a JSON array)", 400)
    flag = overwrite.strip().lower()
    if flag not in ("true", "false"):
        return _json_error("overwrite must be true or false", 400)
    try:
        tree = await _read_upload_tree(files)
        result = skills_import.import_local(tree, selected, flag == "true")
    except skills_import.SkillImportError as e:
        return _json_error(str(e), 400)
    except Exception as e:
        log.warning("local skill import failed: %s", e)
        return _json_error(f"import failed: {e}", 500)
    _sk.SKILLS = _sk.load_skills()
    _sk.rebuild_tools()
    return result


def _safe_skill_filepath(name: str) -> str | None:
    """Resolve a user-supplied skill name to a ``.md`` path *inside* SKILLS_DIR,
    or None if the name would escape it (path traversal). Reject names that
    contain path separators or ``..`` outright, then confirm containment with
    realpath as defense-in-depth."""
    name = (name or "").strip()
    if not name or "/" in name or "\\" in name or os.sep in name or ".." in name:
        return None
    filepath = os.path.join(_sk.SKILLS_DIR, name.replace("_", "-") + ".md")
    root = os.path.realpath(_sk.SKILLS_DIR)
    real = os.path.realpath(filepath)
    if real == root or real.startswith(root + os.sep):
        return filepath
    return None


def _bad_name(names: list[str]) -> Response | None:
    """A 400 when one of ``names`` breaks the rule for a skill name or is the
    name of a built-in tool (the skill would hide that tool)."""
    reserved = None
    for candidate in names:
        if not candidate:
            continue
        if not _sk.valid_skill_name(candidate):
            return _json_error(f"{_sk.SKILL_NAME_RULE} ('{candidate}' is not accepted)", 400)
        reserved = reserved if reserved is not None else _sk.reserved_names()
        if _sk.is_reserved_name(candidate, reserved):
            return _json_error(f"{_sk.RESERVED_NAME_RULE} ('{candidate}' is not accepted)", 400)
    return None


def _name_clash(names: list[str], ignore: str = "") -> Response | None:
    """409 when any of ``names`` (the requested name and the frontmatter name
    the file loads under) is already another skill's name. A save never
    replaces another skill; the user picks a different name."""
    for candidate in names:
        taken = _sk.skill_name_taken(candidate, ignore=ignore)
        if taken:
            return Response(
                content=json.dumps({"error": f"A skill named {taken} already exists"}),
                status_code=409,
                media_type="application/json",
            )
    return None


@router.post("")
async def create_skill(request: Request):
    body = await request.json()
    name = body.get("name", "").strip()
    content = body.get("content", "").strip()
    if not name or not content:
        return Response(
            content=json.dumps({"error": "name and content are required"}),
            status_code=400,
            media_type="application/json",
        )
    filepath = _safe_skill_filepath(name)
    if not filepath:
        return Response(
            content=json.dumps({"error": "Invalid skill name"}),
            status_code=400,
            media_type="application/json",
        )
    bad = _bad_name([name, _sk.frontmatter_name(content)])
    if bad:
        return bad
    clash = _name_clash([name, _sk.frontmatter_name(content)])
    if clash:
        return clash
    if os.path.exists(filepath):
        return Response(
            content=json.dumps({"error": f"A skill named {name} already exists"}),
            status_code=409,
            media_type="application/json",
        )
    with open(filepath, "w") as f:
        f.write(content)
    _sk.SKILLS = _sk.load_skills()
    _sk.rebuild_tools()
    return {"name": name, "created": True}


@router.put("/{name}")
async def update_skill(name: str, request: Request):
    body = await request.json()
    new_content = body.get("content", "").strip()
    new_name = body.get("new_name", "").strip()
    if not new_content:
        return Response(
            content=json.dumps({"error": "content is required"}),
            status_code=400,
            media_type="application/json",
        )
    if _folder_skill_dir(name):
        return Response(
            content=json.dumps(
                {"error": "Folder skills are read-only; edit the files on disk or re-import"}
            ),
            status_code=400,
            media_type="application/json",
        )
    old_file = _sk._find_skill_file(name)
    if not old_file:
        return Response(
            content=json.dumps({"error": "Skill not found"}),
            status_code=404,
            media_type="application/json",
        )
    # A skill that keeps its name can be edited; a new name must obey the rule.
    bad = _bad_name([n for n in (new_name, _sk.frontmatter_name(new_content)) if n != name])
    if bad:
        return bad
    clash = _name_clash([new_name, _sk.frontmatter_name(new_content)], ignore=name)
    if clash:
        return clash
    if new_name and new_name != name:
        new_filepath = _safe_skill_filepath(new_name)
        if not new_filepath:
            return Response(
                content=json.dumps({"error": "Invalid skill name"}),
                status_code=400,
                media_type="application/json",
            )
        old_path = os.path.join(_sk.SKILLS_DIR, old_file)
        # foo_bar -> foo-bar (or a case change on APFS) names the same file:
        # write it in place, never delete what was just written.
        same_file = os.path.exists(new_filepath) and os.path.samefile(new_filepath, old_path)
        if os.path.exists(new_filepath) and not same_file:
            return Response(
                content=json.dumps({"error": f"A skill named {new_name} already exists"}),
                status_code=409,
                media_type="application/json",
            )
        with open(new_filepath, "w") as f:
            f.write(new_content)
        if not same_file:
            os.remove(old_path)
        config = _sk.load_skills_config()
        if name in config.get("disabled", []):
            config["disabled"].remove(name)
            config["disabled"].append(new_name)
            _sk.save_skills_config(config)
    else:
        with open(os.path.join(_sk.SKILLS_DIR, old_file), "w") as f:
            f.write(new_content)
    _sk.SKILLS = _sk.load_skills()
    _sk.rebuild_tools()
    return {"name": new_name or name, "updated": True}


@router.patch("/{name}/toggle")
async def toggle_skill(name: str):
    config = _sk.load_skills_config()
    disabled = config.get("disabled", [])
    if name in disabled:
        disabled.remove(name)
        enabled = True
    else:
        disabled.append(name)
        enabled = False
    config["disabled"] = disabled
    _sk.save_skills_config(config)
    _sk.rebuild_tools()
    return {"name": name, "enabled": enabled}


@router.post("/{name}/reveal")
async def reveal_skill(name: str):
    """Show a skill in Finder: the folder of a folder skill, or the file of a
    one-file skill selected in the skills folder. The name matches as a
    command does ('-' and '_' are the same)."""
    import subprocess

    key = _sk.skill_name_key(name)
    loaded = next((n for n in _sk.SKILLS if _sk.skill_name_key(n) == key), None)
    if not loaded:
        return _json_error(f"no skill {name}", 404)
    skill_dir = _folder_skill_dir(loaded)
    if skill_dir:
        subprocess.Popen(["open", skill_dir])
        return {"name": loaded, "revealed": True}
    rel = _sk._find_skill_file(loaded)
    if not rel:
        return _json_error(f"no file for skill {name}", 404)
    subprocess.Popen(["open", "-R", os.path.join(_sk.SKILLS_DIR, rel)])
    return {"name": loaded, "revealed": True}


@router.patch("/{name}/trust")
async def trust_skill(name: str):
    """Toggle a skill's `trusted` flag. A trusted folder skill may run its own
    bundled scripts without an approval card (command_runs_trusted_skill in
    server/skills.py); validate_command still applies."""
    config = _sk.load_skills_config()
    trusted = config.get("trusted", [])
    if name in trusted:
        trusted.remove(name)
        is_trusted = False
    else:
        trusted.append(name)
        is_trusted = True
    config["trusted"] = trusted
    _sk.save_skills_config(config)
    return {"name": name, "trusted": is_trusted}


@router.delete("/{name}")
async def delete_skill(name: str):
    # Folder skill: remove the whole directory.
    skill_dir = _folder_skill_dir(name)
    if skill_dir:
        import shutil

        try:
            shutil.rmtree(skill_dir)
        except OSError as e:
            # Whatever is left stays loaded as it is on disk; say why.
            _sk.SKILLS = _sk.load_skills()
            _sk.rebuild_tools()
            return Response(
                content=json.dumps({"error": f"Could not delete {skill_dir}: {e}"}),
                status_code=500,
                media_type="application/json",
            )
    else:
        old_file = _sk._find_skill_file(name)
        if not old_file:
            return Response(
                content=json.dumps({"error": "Skill not found"}),
                status_code=404,
                media_type="application/json",
            )
        os.remove(os.path.join(_sk.SKILLS_DIR, old_file))
    config = _sk.load_skills_config()
    changed = False
    for key in ("disabled", "trusted"):
        if name in config.get(key, []):
            config[key].remove(name)
            changed = True
    if changed:
        _sk.save_skills_config(config)
    _sk.SKILLS = _sk.load_skills()
    _sk.rebuild_tools()
    return {"name": name, "deleted": True}


# --- WHISPER.md API ---


@whisper_md_router.get("")
async def get_whisper_md():
    """Get the connected project's WHISPER.md (in the project's folder under the data root)."""
    from server.workspace import get_workspace_path

    ws = get_workspace_path()
    if not ws:
        return {"content": "", "exists": False}
    from server.prompts.rules import project_profile_path

    path = project_profile_path(ws)
    if not os.path.isfile(path):
        return {"content": "", "exists": False, "path": path}
    try:
        with open(path, errors="replace") as f:
            content = f.read()
    except OSError as e:
        # A 200 with empty content would read as "no instructions", and a
        # Save from that editor would overwrite the unreadable file.
        return Response(
            content=json.dumps({"error": f"Could not read {path}: {e}"}),
            status_code=500,
            media_type="application/json",
        )
    return {"content": content, "exists": True, "path": path}


@whisper_md_router.put("")
async def save_whisper_md(request: Request):
    """Save the connected project's WHISPER.md (in the project's folder under the data root)."""
    from server.workspace import get_workspace_path

    ws = get_workspace_path()
    if not ws:
        return Response(
            content=json.dumps({"error": "No workspace connected"}),
            status_code=400,
            media_type="application/json",
        )
    body = await request.json()
    content = body.get("content", "")
    from server.prompts.rules import project_profile_path

    path = project_profile_path(ws)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(content)
        return {"saved": True, "path": path}
    except Exception as e:
        return Response(
            content=json.dumps({"error": str(e)}), status_code=500, media_type="application/json"
        )


@whisper_md_router.delete("")
async def delete_whisper_md():
    """Delete the connected project's WHISPER.md (in the project's folder under the data root)."""
    from server.workspace import get_workspace_path

    ws = get_workspace_path()
    if not ws:
        return Response(
            content=json.dumps({"error": "No workspace connected"}),
            status_code=400,
            media_type="application/json",
        )
    from server.prompts.rules import project_profile_path

    path = project_profile_path(ws)
    if os.path.isfile(path):
        os.remove(path)
    return {"deleted": True}
