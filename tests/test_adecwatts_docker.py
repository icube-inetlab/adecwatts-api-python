"""The driver's Docker files: docker/docker-compose.yml, docker/Dockerfile, .dockerignore.

Nothing here builds, pulls, runs, tags or removes an image or a container, nor
opens a serial port:

* the compose file is rendered by ``docker compose config --format json``
  (read-only, no daemon), skipped without the docker CLI or its compose plugin;
  the port is a fixed fake by-id path, which ``config`` never looks at;
* the Dockerfile is read as Docker reads it, and its RUN instructions run under
  dash (the image's /bin/sh) with a PATH holding only recording stubs, after a
  check that nothing in them could reach the host past those stubs;
* the .dockerignore is evaluated with Docker's matching rules, checked first
  against the examples of Docker's documentation.

What the built image does (its user, entrypoint and contents) is checked on the
bench (docs/hardware-testing.md). Files are located from ``__file__``: the suite
also runs from monitoring's root.
"""

import json
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCKER_DIR = REPO_ROOT / "docker"
COMPOSE_FILE = DOCKER_DIR / "docker-compose.yml"
DOCKERFILE = DOCKER_DIR / "Dockerfile"
DOCKERIGNORE = REPO_ROOT / ".dockerignore"
PYPROJECT = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())

LABEL = "org.icube.adecwatts-dev"
REQUIRED = ("ADECWATTS_PORT", "ADECWATTS_CONFIG_DIR", "ADECWATTS_OUTPUT_DIR")
PORT = "/dev/serial/by-id/usb-Silicon_Labs_CP2102_USB_to_UART_Bridge_Controller_0001-if00-port0"
OTHER_PORT = "/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_A50285BI-if00-port0"
# python:3.12-slim's PATH, the one an ENV PATH=...:${PATH} extends.
BASE_PATH = "/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin"


# --- docker compose config ---------------------------------------------------------------


@pytest.fixture(scope="module")
def compose_cli() -> None:
    """``docker compose`` to render the file (``config`` changes nothing, needs no daemon)."""
    if shutil.which("docker") is None:
        pytest.skip("docker not installed")
    probe = subprocess.run(["docker", "compose", "version"], capture_output=True, text=True,
                           check=False, timeout=60)
    if probe.returncode != 0:
        pytest.skip("docker compose not available")


@dataclass
class _Dirs:
    root: Path
    config: Path
    output: Path
    cwd: Path


@pytest.fixture
def dirs(tmp_path) -> _Dirs:
    config, output, cwd = tmp_path / "config", tmp_path / "out", tmp_path / "cwd"
    for directory in (config, output, cwd):
        directory.mkdir()
    (config / "adecwatts.toml").write_text("# the host's TOML\n")
    return _Dirs(tmp_path, config, output, cwd)


def _settings(dirs: _Dirs, port: str = PORT, **more: str) -> dict[str, str]:
    return {"ADECWATTS_PORT": port, "ADECWATTS_CONFIG_DIR": str(dirs.config),
            "ADECWATTS_OUTPUT_DIR": str(dirs.output), **more}


def _render(dirs: _Dirs, settings: dict[str, str]) -> subprocess.CompletedProcess:
    """``docker compose -f docker/docker-compose.yml config`` as JSON, from an empty directory.

    Its environment is PATH, HOME (where the compose plugin lives) and ``settings``.
    """
    return subprocess.run(
        ["docker", "compose", "-f", str(COMPOSE_FILE), "config", "--format", "json"],
        cwd=dirs.cwd, env={"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/"),
                           **settings},
        capture_output=True, text=True, check=False, timeout=60)


def _document(result: subprocess.CompletedProcess) -> dict:
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _service(result: subprocess.CompletedProcess) -> dict:
    services = _document(result)["services"]
    assert list(services) == ["adecwatts"]
    return services["adecwatts"]


def _tree(directory: Path) -> dict[str, tuple[bool, int, int]]:
    """Every entry below ``directory``: (is a directory, size, mtime in ns)."""
    return {path.relative_to(directory).as_posix(): (path.is_dir(), path.stat().st_size,
                                                     path.stat().st_mtime_ns)
            for path in directory.rglob("*")}


def _errors(stderr: str) -> list[str]:
    """compose's error lines: its "not set, defaulting to a blank string" warnings left out."""
    return [line for line in stderr.splitlines() if "level=warning" not in line]


@pytest.mark.usefixtures("compose_cli")
class TestCompose:
    """docker/docker-compose.yml as ``docker compose config`` renders it."""

    def test_it_renders_one_service_adecwatts(self, dirs):
        document = _document(_render(dirs, _settings(dirs)))
        assert list(document["services"]) == ["adecwatts"]

    def test_the_three_settings_alone_render_it_without_a_warning(self, dirs):
        # No other variable read (a typo defaults to blank with only a warning).
        result = _render(dirs, _settings(dirs))
        assert (result.returncode, result.stderr) == (0, "")

    def test_the_image_it_builds_runs_as_1000_1000_in_group_dialout(self, dirs, dash, tmp_path):
        # The build args compose passes (none today) reach the Dockerfile's UID and GID.
        build = _service(_render(dirs, _settings(dirs)))["build"]
        args = {name: value for name, value in (build.get("args") or {}).items()
                if value is not None}
        image = _image_from_text((Path(build["context"]) / build["dockerfile"]).read_text(), args)
        uid, gid, groups = _image_user(_Build(image, _run_steps(image, dash, tmp_path)))
        assert (uid, gid) == (1000, 1000)
        assert "dialout" in groups

    @pytest.mark.parametrize("port", [PORT, OTHER_PORT], ids=["cp2102", "ftdi"])
    def test_it_maps_the_port_alone_at_its_own_path_unprivileged_and_offline(self, dirs, port):
        service = _service(_render(dirs, _settings(dirs, port)))
        assert service.get("privileged", False) is False
        assert service["network_mode"] == "none"
        assert not service.get("ports")
        # One mapping, the same path inside and out: one TOML serves host and container.
        assert [(device["source"], device["target"]) for device in service["devices"]] == [
            (port, port)]
        # Read and write: a mapping limited to r makes the port's open fail
        # (EPERM, docs/hardware-testing.md, H15).
        assert set("rw") <= set(service["devices"][0].get("permissions", "rwm"))
        assert not service.get("device_cgroup_rules")
        assert "dialout" in service["group_add"]
        assert not service.get("cap_add")

    def test_it_mounts_the_config_read_only_the_outputs_writable_and_nothing_else(self, dirs):
        document = _document(_render(dirs, _settings(dirs)))
        service = document["services"]["adecwatts"]
        mounts = {volume["target"]: volume for volume in service["volumes"]}
        assert len(service["volumes"]) == 2
        assert sorted(mounts) == ["/config", "/data"]
        config, data = mounts["/config"], mounts["/data"]
        assert (config["type"], config["source"], config.get("read_only", False)) == (
            "bind", str(dirs.config), True)
        assert (data["type"], data["source"], data.get("read_only", False)) == (
            "bind", str(dirs.output), False)
        for key in ("tmpfs", "volumes_from", "secrets", "configs"):
            assert not service.get(key), key
        assert "volumes" not in document

    @pytest.mark.parametrize(("image", "expected"), [
        (None, "adecwatts-dev"),
        ("", "adecwatts-dev"),
        ("registry.example.org/inetlab/adecwatts:p5", "registry.example.org/inetlab/adecwatts:p5"),
    ], ids=["unset", "empty", "named"])
    def test_the_image_is_adecwatts_dev_unless_named(self, dirs, image, expected):
        settings = _settings(dirs) if image is None else _settings(dirs, ADECWATTS_IMAGE=image)
        assert _service(_render(dirs, settings))["image"] == expected

    def test_it_builds_the_dockerfile_from_the_repository_root_labelled(self, dirs):
        build = _service(_render(dirs, _settings(dirs)))["build"]
        assert Path(build["context"]).resolve() == REPO_ROOT
        assert (Path(build["context"]) / build["dockerfile"]).resolve() == DOCKERFILE
        assert build.get("target") is None  # the Dockerfile's last stage, the image
        assert (build.get("labels") or {}).get(LABEL) == "1"

    def test_the_container_carries_the_label(self, dirs):
        service = _service(_render(dirs, _settings(dirs)))
        assert (service.get("labels") or {}).get(LABEL) == "1"

    def test_the_image_s_entrypoint_user_and_working_directory_stay(self, dirs):
        service = _service(_render(dirs, _settings(dirs)))
        # tini stays PID 1: no entrypoint of its own, no docker-init ahead of it.
        assert service.get("entrypoint") is None
        assert not service.get("init")
        assert service.get("working_dir") in (None, "/data")
        user = service.get("user")
        assert user is None or not {user.partition(":")[0], user.partition(":")[2]} & {
            "root", "0"}, user

    @pytest.mark.parametrize("variable", REQUIRED)
    @pytest.mark.parametrize("value", [None, ""], ids=["unset", "empty"])
    def test_a_required_setting_unset_or_empty_is_refused_writing_nothing(self, dirs, variable,
                                                                           value):
        settings = _settings(dirs)
        if value is None:
            del settings[variable]
        else:
            settings[variable] = value
        before, docker_before = _tree(dirs.root), _tree(DOCKER_DIR)
        result = _render(dirs, settings)
        assert result.returncode != 0
        assert result.stdout == ""
        # Named by the refusal itself, not only by a blank-default warning.
        assert [line for line in _errors(result.stderr) if variable in line], result.stderr
        assert _tree(dirs.root) == before
        assert _tree(DOCKER_DIR) == docker_before


# --- the Dockerfile, read as Docker reads it ---------------------------------------------


_INSTRUCTION = re.compile(r"\s*([A-Za-z]+)(?:\s+(.*?))?\s*$", re.S)


def _dockerfile_instructions(text: str) -> list[tuple[str, str]]:
    """(KEYWORD, arguments) of each instruction, in order.

    Continuation lines are joined as Docker joins them (backslash and newline
    removed), comment and empty lines dropped, inside an instruction too.
    Refused: an escape directive (another continuation character), heredocs.
    """
    instructions: list[tuple[str, str]] = []
    pending: str | None = None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            assert not re.match(r"#\s*escape\s*=", stripped, re.I), line
            continue
        joined = line if pending is None else pending + line
        if joined.rstrip().endswith("\\"):
            pending = joined.rstrip()[:-1]
            continue
        pending = None
        match = _INSTRUCTION.match(joined)
        assert match, joined
        keyword, arguments = match.group(1).upper(), match.group(2) or ""
        assert "<<" not in arguments, f"a heredoc: {joined}"
        instructions.append((keyword, arguments))
    assert pending is None, "a continuation at the end of the Dockerfile"
    return instructions


_VARIABLE = re.compile(r"\$(?:\{(?P<braced>[A-Za-z_]\w*)(?P<op>:[-+])?(?P<word>[^}]*)\}"
                       r"|(?P<bare>[A-Za-z_]\w*))")


def _expand(text: str, variables: dict[str, str]) -> str:
    """Docker's substitution of ``$NAME``, ``${NAME}``, ``${NAME:-word}``, ``${NAME:+word}``."""
    def substitute(match: re.Match) -> str:
        value = variables.get(match["braced"] or match["bare"], "")
        if match["op"] == ":-":
            return value or match["word"]
        if match["op"] == ":+":
            return match["word"] if value else ""
        assert not match["word"], f"substitution not modelled: {match.group(0)}"
        return value

    expanded = _VARIABLE.sub(substitute, text)
    assert "$" not in expanded, f"substitution not modelled: {text}"
    return expanded


def _declarations(arguments: str) -> list[tuple[str, str | None]]:
    """ARG NAME[=default]..."""
    return [(word.partition("=")[0], word.partition("=")[2] if "=" in word else None)
            for word in shlex.split(arguments)]


def _env_pairs(arguments: str) -> list[tuple[str, str]]:
    words = shlex.split(arguments)
    if words and "=" not in words[0]:  # the legacy ENV NAME value
        name, _, value = arguments.strip().partition(" ")
        return [(name, value.strip())]
    return [(word.partition("=")[0], word.partition("=")[2]) for word in words]


def _exec_form(arguments: str) -> list[str] | str:
    """The JSON (exec) form as a list, else the shell form as its string."""
    if arguments.startswith("["):
        try:
            value = json.loads(arguments)
        except json.JSONDecodeError:
            return arguments
        if isinstance(value, list) and all(isinstance(word, str) for word in value):
            return value
    return arguments


def _flags_and_body(arguments: str) -> tuple[list[str], str]:
    match = re.match(r"((?:--\S+\s+)*)(.*)", arguments, re.S)
    return match.group(1).split(), match.group(2)


def _copy_parts(arguments: str) -> tuple[list[str], list[str], str]:
    """COPY/ADD [--flags] sources... dest, either form."""
    flags, body = _flags_and_body(arguments)
    words = json.loads(body) if body.startswith("[") else shlex.split(body)
    assert len(words) >= 2, arguments
    return flags, words[:-1], words[-1]


@dataclass
class _Step:
    """An instruction of the image's stages, with the ARG/ENV values and WORKDIR it sees."""

    position: int
    keyword: str
    arguments: str
    variables: dict[str, str]
    workdir: str


@dataclass
class _Image:
    """The final stage (with the stages it builds on) as Docker interprets it."""

    base: str
    steps: list[_Step]
    env: dict[str, str]
    workdir: str
    user: str | None
    user_position: int | None
    entrypoint: list[str] | str | None
    cmd: list[str] | str | None


_MODELLED = {"RUN", "COPY", "ADD", "LABEL", "EXPOSE", "VOLUME", "STOPSIGNAL", "HEALTHCHECK",
             "ARG", "ENV", "WORKDIR", "USER", "ENTRYPOINT", "CMD"}


def _image_from_text(text: str, build_args: dict[str, str] | None = None) -> _Image:
    build_args = build_args or {}
    global_args: dict[str, str] = {}
    stages: list[tuple[str, str | None, list[tuple[int, str, str]]]] = []
    for position, (keyword, arguments) in enumerate(_dockerfile_instructions(text)):
        if keyword == "FROM":
            words = [word for word in shlex.split(arguments) if not word.startswith("--")]
            assert len(words) == 1 or (len(words) == 3 and words[1].lower() == "as"), arguments
            stages.append((_expand(words[0], global_args), words[2] if len(words) == 3 else None,
                           []))
        elif not stages:
            assert keyword == "ARG", f"{keyword} before the first FROM"
            for name, default in _declarations(arguments):
                value = build_args.get(name, default)
                if value is not None:
                    global_args[name] = value
        else:
            stages[-1][2].append((position, keyword, arguments))
    assert stages, "no FROM"
    names = {name: index for index, (_, name, _) in enumerate(stages) if name}
    chain = [len(stages) - 1]
    while stages[chain[0]][0] in names:
        chain.insert(0, names[stages[chain[0]][0]])

    env = {"PATH": BASE_PATH}
    workdir, user, user_position = "/", None, None
    entrypoint: list[str] | str | None = None
    cmd: list[str] | str | None = None
    steps: list[_Step] = []
    for index in chain:
        arg_values: dict[str, str] = {}
        # BuildKit's cmdSet is per stage: a parent stage's CMD is a base image's.
        cmd_set = False
        for position, keyword, arguments in stages[index][2]:
            assert keyword in _MODELLED, f"{keyword}: not modelled by this test"
            variables = {**arg_values, **env}
            if keyword == "ARG":
                for name, default in _declarations(arguments):
                    value = build_args.get(name)
                    if value is None and default is not None:
                        value = _expand(default, variables)
                    if value is None:
                        value = global_args.get(name)
                    if value is not None:
                        arg_values[name] = value
            elif keyword == "ENV":
                # Every pair sees the values from before the instruction.
                env.update({name: _expand(value, variables)
                            for name, value in _env_pairs(arguments)})
            elif keyword == "WORKDIR":
                workdir = posixpath.normpath(posixpath.join(workdir,
                                                            _expand(arguments, variables)))
            elif keyword == "USER":
                user, user_position = _expand(arguments, variables), position
            elif keyword == "ENTRYPOINT":
                entrypoint = _exec_form(arguments)
                if not cmd_set:
                    cmd = None  # an ENTRYPOINT resets the CMD inherited from the base
            elif keyword == "CMD":
                cmd, cmd_set = _exec_form(arguments), True
            steps.append(_Step(position, keyword, arguments, variables, workdir))
    return _Image(stages[chain[0]][0], steps, env, workdir, user, user_position, entrypoint, cmd)


def _image(build_args: dict[str, str] | None = None) -> _Image:
    return _image_from_text(DOCKERFILE.read_text(), build_args)


# --- RUN instructions under dash, every command a recording stub -------------------------


_STUBBED = ("apt-get", "apt", "rm", "groupadd", "useradd", "usermod", "uv", "mkdir", "chown",
            "chmod", "ln", "touch", "__cd")
_STUB = """\
import json, os, sys
record = {"command": os.path.basename(sys.argv[0]), "argv": sys.argv[1:],
          "env": {k: v for k, v in os.environ.items() if k.startswith("UV_")}}
with open(os.environ["STUB_LOG"], "a") as log:
    log.write(json.dumps(record) + "\\n")
"""
# What could run something other than a stub, or change the host without one.
_REFUSED_COMMANDS = {"eval", "exec", ".", "source", "command", "builtin", "env", "xargs", "sudo",
                     "su", "sh", "dash", "bash", "kill", "trap", "ulimit", "umask", "alias",
                     "nohup", "timeout", "nice", "chroot", "hash"}
_SHELL_WORDS = {"if", "then", "else", "elif", "fi", "for", "while", "until", "do", "done",
                "case", "esac", "!", "{", "}", "in", "function", "select"}


def _assert_runnable(script: str) -> None:
    """Refuse a script that could reach the host past the stubs, or that the model misreads.

    With PATH holding only the stubs, a command runs the host's only if named by a
    path or a variable, through a builtin that runs another command, or with
    PATH reset; redirections and command substitutions are refused as well, and
    subshells (where a ``cd`` would not last).
    """
    assert "$(" not in script and "`" not in script, f"command substitution: {script}"
    lexer = shlex.shlex(script, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    at_command = True
    for token in lexer:
        if token and set(token) <= set("();<>|&"):
            assert not set(token) & set("<>()"), f"a redirection or a subshell: {script}"
            at_command = True
            continue
        assert not token.startswith(("PATH=", "ENV=")), f"PATH reset: {script}"
        if not at_command or re.fullmatch(r"[A-Za-z_]\w*=.*", token, re.S):
            continue
        assert "/" not in token and "$" not in token, (
            f"a command named by a path or a variable ({token!r}): {script}")
        assert token not in _REFUSED_COMMANDS | _SHELL_WORDS, f"{token!r}: {script}"
        at_command = False


@dataclass
class _Call:
    """A stubbed command a RUN called, with the UV_* environment and the cwd it ran in."""

    command: str
    argv: list[str]
    env: dict[str, str]
    position: int
    cwd: str


def _run_steps(image: _Image, dash: str, directory: Path) -> list[_Call]:
    """Every RUN of the image's stages, in order, each in a fresh dash as Docker runs it."""
    bin_dir, log = directory / "stub-bin", directory / "stub-calls.jsonl"
    bin_dir.mkdir(exist_ok=True)
    for name in _STUBBED:
        stub = bin_dir / name
        stub.write_text(f"#!{sys.executable} -I\n{_STUB}")
        stub.chmod(0o755)
    calls: list[_Call] = []
    for step in image.steps:
        if step.keyword != "RUN":
            continue
        _, script = _flags_and_body(step.arguments)
        assert not script.startswith("["), f"RUN in exec form: {step.arguments}"
        _assert_runnable(script)
        log.write_text("")
        env = {**step.variables, "PATH": str(bin_dir), "HOME": str(directory),
               "STUB_LOG": str(log)}
        result = subprocess.run([dash, "-c", 'cd() { __cd "$@"; }\n' + script], env=env,
                                cwd=directory, capture_output=True, text=True, check=False,
                                timeout=60)
        assert result.returncode == 0, (
            f"RUN {script!r} failed under the stubs (a command not stubbed?): {result.stderr}")
        cwd = step.workdir
        for line in log.read_text().splitlines():
            record = json.loads(line)
            if record["command"] == "__cd":
                assert len(record["argv"]) == 1, record
                cwd = posixpath.normpath(posixpath.join(cwd, record["argv"][0]))
                continue
            calls.append(_Call(record["command"], record["argv"], record["env"], step.position,
                               cwd))
    return calls


@dataclass
class _Build:
    image: _Image
    calls: list[_Call]


def _build(dash: str, directory: Path, build_args: dict[str, str] | None = None) -> _Build:
    image = _image(build_args)
    return _Build(image, _run_steps(image, dash, directory))


@pytest.fixture(scope="module")
def dash() -> str:
    path = shutil.which("dash")
    if path is None:
        pytest.skip("dash (the image's /bin/sh) not installed")
    return path


@pytest.fixture(scope="module")
def build(dash, tmp_path_factory) -> _Build:
    return _build(dash, tmp_path_factory.mktemp("dockerfile-stubs"))


@pytest.fixture(scope="module")
def image() -> _Image:
    return _image()


# --- accounts, as shadow's groupadd/useradd/usermod make them ----------------------------


def _getopt(argv: list[str], values: dict[str, str], flags: dict[str, str]
            ) -> tuple[dict[str, str | bool], list[str]]:
    """getopt_long: options anywhere, short ones combined, ``--name=value``; unknown refused."""
    options: dict[str, str | bool] = {}
    positionals: list[str] = []
    words = list(argv)
    while words:
        word = words.pop(0)
        if word == "--":
            positionals += words
            break
        if word.startswith("--"):
            name, equals, value = word.partition("=")
            if name in values:
                options[values[name]] = value if equals else words.pop(0)
            else:
                assert name in flags and not equals, f"option not modelled: {word}"
                options[flags[name]] = True
        elif word.startswith("-") and len(word) > 1:
            letters = word[1:]
            while letters:
                short, letters = "-" + letters[0], letters[1:]
                if short in values:
                    options[values[short]] = letters or words.pop(0)
                    letters = ""
                else:
                    assert short in flags, f"option not modelled: {short} in {word}"
                    options[flags[short]] = True
        else:
            positionals.append(word)
    return options, positionals


def _spellings(*names: str) -> dict[str, str]:
    """{"-u": "uid", "--uid": "uid"} from "u:uid"."""
    table = {}
    for name in names:
        short, _, long = name.partition(":")
        table.update({f"--{long}": long, **({f"-{short}": long} if short else {})})
    return table


_GROUPADD = (_spellings("g:gid", "K:key", "p:password"),
             _spellings("f:force", "r:system", "o:non-unique"))
_USERADD = (_spellings("u:uid", "g:gid", "G:groups", "s:shell", "d:home-dir", "c:comment",
                       "k:skel", "K:key", "e:expiredate", "f:inactive", "b:base-dir",
                       "p:password"),
            _spellings("M:no-create-home", "m:create-home", "N:no-user-group", "U:user-group",
                       "r:system", "l:no-log-init", "o:non-unique"))
_USERMOD = (_spellings("G:groups", "g:gid", "u:uid", "s:shell", "d:home", "c:comment"),
            _spellings("a:append", "m:move-home"))


@dataclass
class _Account:
    uid: int | None
    gid: int | None
    groups: list[str] = field(default_factory=list)
    created_at: int = -1


def _number(value: str | bool | None) -> int | None:
    return int(value) if isinstance(value, str) and value.isdigit() else None


# Debian's base-passwd groups, in python:3.12-slim before the build adds any.
BASE_GROUPS = {"root": 0, "daemon": 1, "bin": 2, "sys": 3, "adm": 4, "tty": 5, "disk": 6,
               "lp": 7, "mail": 8, "news": 9, "uucp": 10, "man": 12, "proxy": 13, "kmem": 15,
               "dialout": 20, "fax": 21, "voice": 22, "cdrom": 24, "floppy": 25, "tape": 26,
               "sudo": 27, "audio": 29, "dip": 30, "www-data": 33, "backup": 34, "operator": 37,
               "list": 38, "irc": 39, "src": 40, "shadow": 42, "utmp": 43, "video": 44,
               "sasl": 45, "plugdev": 46, "staff": 50, "games": 60, "users": 100,
               "nogroup": 65534}


def _accounts(calls: list[_Call]) -> tuple[dict[str, int | None], dict[str, _Account]]:
    """The groups and users the build creates; an id left to the tool is None (unknown).

    As the tools do, a group named (``-g``, ``-G``) must exist: the base image's
    or one the build created; otherwise the call, and so the build, fails.
    """
    groups: dict[str, int | None] = dict(BASE_GROUPS)
    users: dict[str, _Account] = {}

    def gid_of(value: str | bool | None) -> int | None:
        number = _number(value)
        if number is not None:
            assert number in groups.values(), f"group {value} does not exist"
            return number
        assert str(value) in groups, f"group {value} does not exist"
        return groups[str(value)]

    def members_of(value: str | bool | None) -> list[str]:
        members = [name for name in str(value or "").split(",") if name]
        for name in members:
            gid_of(name)
        return members

    for call in calls:
        if call.command == "groupadd":
            options, names = _getopt(call.argv, *_GROUPADD)
            assert len(names) == 1 and names[0] not in groups, call.argv
            groups[names[0]] = _number(options.get("gid"))
        elif call.command == "useradd":
            options, names = _getopt(call.argv, *_USERADD)
            assert len(names) == 1 and names[0] not in users, call.argv
            gid = gid_of(options["gid"]) if "gid" in options else None
            users[names[0]] = _Account(_number(options.get("uid")), gid,
                                       members_of(options.get("groups")), call.position)
        elif call.command == "usermod":
            options, names = _getopt(call.argv, *_USERMOD)
            assert len(names) == 1 and names[0] in users, f"usermod not modelled: {call.argv}"
            account = users[names[0]]
            if "groups" in options:
                members = members_of(options["groups"])
                account.groups = account.groups + members if options.get("append") else members
            if "gid" in options:
                account.gid = gid_of(options["gid"])
            if "uid" in options:
                account.uid = _number(options["uid"])
    return groups, users


def _image_user(build: _Build) -> tuple[int | None, int | None, list[str]]:
    """(uid, gid, supplementary groups) the image runs as: its USER, the build's accounts."""
    image = build.image
    assert image.user, "no USER: the image would run as root"
    name, _, group = image.user.partition(":")
    assert name not in ("root", "0") and group not in ("root", "0"), image.user
    groups, users = _accounts(build.calls)
    if name not in users:
        found = [login for login, account in users.items()
                 if name.isdigit() and account.uid == int(name)]
        assert len(found) == 1, f"USER {image.user}: no account the build creates ({users})"
        name = found[0]
    account = users[name]
    assert image.user_position > account.created_at, "USER before the account exists"
    gid = account.gid
    if group:
        gid = int(group) if group.isdigit() else groups.get(group)
    return account.uid, gid, account.groups


def _user_at(image: _Image, position: int) -> str:
    """The user (name part) a step at ``position`` runs as: the last USER before it, else root."""
    user = "root"  # python:3.12-slim sets no USER
    for step in image.steps:
        if step.position < position and step.keyword == "USER":
            user = _expand(step.arguments, step.variables).partition(":")[0]
    return "root" if user == "0" else user


# --- uv ----------------------------------------------------------------------------------


_UV_VALUES = {"--group", "--no-group", "--only-group", "--python", "-p", "--project",
              "--directory", "--extra", "--no-extra", "--package", "--cache-dir", "--index",
              "--index-url", "--default-index", "--extra-index-url", "--find-links", "-f",
              "--config-file", "--color", "--python-preference", "--link-mode",
              "--no-install-package", "--reinstall-package", "--refresh-package",
              "--upgrade-package", "-P", "--prerelease", "--resolution", "--exclude-newer",
              "--keyring-provider", "--index-strategy", "--config-setting", "-C",
              "--no-build-package", "--no-binary-package", "--allow-insecure-host", "--script",
              "--output-format"}


def _uv_words(argv: list[str]) -> tuple[dict[str, list[str]], set[str], list[str]]:
    """uv's options taking a value, its flags, its positionals (the subcommand first)."""
    values: dict[str, list[str]] = {}
    flags: set[str] = set()
    positionals: list[str] = []
    words = list(argv)
    while words:
        word = words.pop(0)
        if word.startswith("-"):
            name, equals, value = word.partition("=")
            if name in _UV_VALUES:
                values.setdefault(name, []).append(value if equals else words.pop(0))
            else:
                flags.add(name)
        else:
            positionals.append(word)
    return values, flags, positionals


def _truthy(env: dict[str, str], name: str) -> bool:
    return env.get(name, "").lower() in ("1", "true", "yes", "on")


def _syncs(build: _Build) -> list[_Call]:
    syncs = [call for call in build.calls
             if call.command == "uv" and _uv_words(call.argv)[2][:1] == ["sync"]]
    assert syncs, "no uv sync in the image's stages"
    return syncs


def _project(call: _Call) -> str:
    values, _, _ = _uv_words(call.argv)
    directory = posixpath.join(call.cwd, *values.get("--directory", [])[-1:])
    return posixpath.normpath(posixpath.join(directory, *values.get("--project", [])[-1:]))


def _environment(call: _Call) -> str:
    """The virtual environment uv sync fills: UV_PROJECT_ENVIRONMENT, else <project>/.venv."""
    return posixpath.normpath(posixpath.join(
        _project(call), call.env.get("UV_PROJECT_ENVIRONMENT", ".venv")))


def _landed(image: _Image, before: int, names: tuple[str, ...] = ("pyproject.toml", "uv.lock")
            ) -> set[str]:
    """Where the context's ``names`` land in the image through the COPY/ADD before ``before``.

    As Docker copies: a file named lands at its basename in a directory
    destination, a directory's contents (not the directory) land in the destination.
    """
    landed = set()
    for step in image.steps:
        if step.position >= before or step.keyword not in ("COPY", "ADD"):
            continue
        flags, sources, dest = _copy_parts(step.arguments)
        if any(flag.startswith("--from") for flag in flags):
            continue
        into_directory = dest.endswith("/") or len(sources) > 1
        dest = posixpath.join(step.workdir, _expand(dest, step.variables))
        for source in map(posixpath.normpath, sources):
            if source == ".":
                landed |= {posixpath.join(dest, name) for name in names}
            elif source in names:
                landed.add(posixpath.join(dest, posixpath.basename(source)) if into_directory
                           else dest)
            else:
                landed |= {posixpath.join(dest, name[len(source) + 1:]) for name in names
                           if name.startswith(source + "/")}
    return {posixpath.normpath(path) for path in landed}


# --- tini --------------------------------------------------------------------------------


_TINI_FLAGS = {"-s", "-v", "-vv", "-vvv", "-w", "-g"}
_TINI_VALUES = {"-p", "-e"}


def _tini_program(entrypoint: list[str] | str | None) -> tuple[str, str]:
    """(tini, the program it runs) of an exec-form ENTRYPOINT: tini's options, ``--``, one word."""
    assert isinstance(entrypoint, list) and entrypoint, (
        f"ENTRYPOINT {entrypoint!r}: not in exec form, /bin/sh would be PID 1")
    assert posixpath.basename(entrypoint[0]) in ("tini", "tini-static"), entrypoint
    rest = entrypoint[1:]
    if "--" in rest:
        options, program = rest[:rest.index("--")], rest[rest.index("--") + 1:]
    else:
        count = 0
        while count < len(rest) and rest[count].startswith("-"):
            count += 2 if rest[count] in _TINI_VALUES else 1
        options, program = rest[:count], rest[count:]
    words = iter(options)
    for word in words:
        assert word in _TINI_FLAGS | _TINI_VALUES, f"tini option {word!r} in {entrypoint}"
        if word in _TINI_VALUES:
            next(words)
    # One word: a fixed subcommand would make the default command more than --help.
    assert len(program) == 1, entrypoint
    return entrypoint[0], program[0]


def _apt_installs(call: _Call) -> list[str]:
    if call.command not in ("apt-get", "apt"):
        return []
    words, positionals = list(call.argv), []
    while words:
        word = words.pop(0)
        if word in ("-o", "-t", "-c"):
            words.pop(0)
        elif not word.startswith("-"):
            positionals.append(word)
    if positionals[:1] != ["install"]:
        return []
    return [word.split("=")[0] for word in positionals[1:]]


# --- the stub machinery's own checks -----------------------------------------------------


class TestTheStubs:
    """The Dockerfile model and its stubbed RUNs, on Dockerfiles written here."""

    @pytest.mark.parametrize("script", [
        "/bin/rm -rf /tmp/x",
        "cd /opt && ./setup.sh",
        "echo x > /etc/y",
        "apt-get install tini 2>&1",
        "uv sync $(id -u)",
        "uv sync `id -u`",
        "PATH=/usr/bin rm -rf /x",
        "export PATH=/usr/bin && rm -rf /x",
        "$TOOL --version",
        "eval rm -rf /x",
        "env rm -rf /x",
        "(cd /opt && uv sync)",
        "if true; then rm -rf /x; fi",
    ])
    def test_a_script_that_could_reach_the_host_is_refused(self, script):
        with pytest.raises(AssertionError):
            _assert_runnable(script)

    def test_a_run_records_its_commands_with_their_cwd_and_uv_environment(self, dash, tmp_path):
        image = _image_from_text(
            "FROM python:3.12-slim\nWORKDIR /w\nARG N=7\nENV UV_FROZEN=1\n"
            "RUN cd sub \\\n    && uv sync --no-dev \\\n    # a comment line\n"
            "    && useradd -u \"${N}\" y\nWORKDIR /data\nRUN mkdir out\n")
        calls = _run_steps(image, dash, tmp_path)
        assert [(call.command, call.argv, call.cwd) for call in calls] == [
            ("uv", ["sync", "--no-dev"], "/w/sub"), ("useradd", ["-u", "7", "y"], "/w/sub"),
            ("mkdir", ["out"], "/data")]
        assert calls[0].env == {"UV_FROZEN": "1"}

    def test_a_command_not_stubbed_fails_the_run_and_never_reaches_the_host_s(self, dash,
                                                                               tmp_path):
        image = _image_from_text(f"FROM python:3.12-slim\nRUN touch ok && cp -r {tmp_path} x\n")
        with pytest.raises(AssertionError, match="failed under the stubs"):
            _run_steps(image, dash, tmp_path)
        assert not (tmp_path / "x").exists()

    def test_build_args_reach_the_args_the_stage_declares_only(self, dash, tmp_path):
        image = _image_from_text(
            "ARG G=5\nFROM python:3.12-slim\nARG A=1\nARG G\nRUN useradd -u \"$A\" -g \"$G\""
            " -G \"${B:-none}\" u\n", {"A": "2", "B": "3"})
        assert [call.argv for call in _run_steps(image, dash, tmp_path)] == [
            ["-u", "2", "-g", "5", "-G", "none", "u"]]

    def test_the_account_model_reads_shadow_s_options(self):
        calls = [_Call("groupadd", ["--gid=1001", "g"], {}, 1, "/"),
                 _Call("useradd", ["-u", "1002", "-g", "g", "-MG", "dialout,plugdev", "u"], {},
                       1, "/"),
                 _Call("usermod", ["-aG", "audio", "u"], {}, 2, "/"),
                 _Call("useradd", ["v", "--uid=9"], {}, 3, "/")]
        groups, users = _accounts(calls)
        assert groups == {**BASE_GROUPS, "g": 1001}
        assert users["u"] == _Account(1002, 1001, ["dialout", "plugdev", "audio"], 1)
        assert users["v"] == _Account(9, None, [], 3)  # its user group's id is the tool's
        for argv in (["--bogus", "u"], ["-g", "4321", "u"], ["-g", "nogroup2", "u"],
                     ["-G", "dialout,missing", "u"]):
            with pytest.raises(AssertionError):
                _accounts([_Call("useradd", argv, {}, 1, "/")])

    def test_the_image_model_follows_the_last_stage_and_its_parents(self):
        image = _image_from_text(
            "ARG PY=3.12\nFROM python:${PY}-slim AS base\nENV A=1\nUSER nobody\n"
            "FROM busybox AS other\nWORKDIR /elsewhere\nFROM base\nENV B=\"$A:x\"\n"
            "WORKDIR data\nCMD [\"x\"]\nENTRYPOINT [\"e\"]\n")
        assert image.base == "python:3.12-slim"
        assert (image.env["B"], image.workdir, image.user) == ("1:x", "/data", "nobody")
        assert (image.entrypoint, image.cmd) == (["e"], ["x"])
        # An ENTRYPOINT drops the CMD a base image set, not one set after it.
        assert _image_from_text("FROM a\nENTRYPOINT [\"e\"]\n").cmd is None
        assert _image_from_text("FROM a\nCMD echo hi\n").cmd == "echo hi"
        # A parent stage's CMD counts as a base image's: the child's ENTRYPOINT drops it.
        assert _image_from_text(
            "FROM a AS b\nCMD [\"x\"]\nFROM b\nENTRYPOINT [\"e\"]\n").cmd is None
        assert _image_from_text(
            "FROM a AS b\nENTRYPOINT [\"e\"]\nFROM b\nCMD [\"x\"]\n").cmd == ["x"]

    def test_the_copy_model_lands_files_where_docker_does(self):
        # A named file at its basename, a directory's contents (not the directory), a file
        # copied to a file path; nothing from another stage or after the step asked about.
        image = _image_from_text(
            "FROM a\nWORKDIR /w\nCOPY protocol/codec.py ./\nCOPY tools /opt/t\n"
            "COPY uv.lock /opt/lock\nCOPY --from=a cli.py /x/\nRUN true\nCOPY . /late/\n")
        names = ("protocol/codec.py", "tools/pty_replay.py", "uv.lock", "cli.py")
        assert _landed(image, image.steps[-2].position, names) == {
            "/w/codec.py", "/opt/t/pty_replay.py", "/opt/lock"}
        assert _landed(image, image.steps[-1].position + 1, names) == {
            "/w/codec.py", "/opt/t/pty_replay.py", "/opt/lock", "/late/protocol/codec.py",
            "/late/tools/pty_replay.py", "/late/uv.lock", "/late/cli.py"}


# --- docker/Dockerfile -------------------------------------------------------------------


class TestDockerfile:
    """docker/Dockerfile (context: the repository root), read; its RUNs under stubs."""

    def test_the_image_is_python_3_12_slim(self, image):
        assert re.fullmatch(r"(docker\.io/)?(library/)?python:3\.12-slim(@sha256:[0-9a-f]{64})?",
                            image.base), image.base

    def test_it_runs_as_a_non_root_user_1000_1000_in_group_dialout(self, build):
        uid, gid, groups = _image_user(build)
        assert (uid, gid) == (1000, 1000)
        assert "dialout" in groups

    @pytest.mark.parametrize(("build_args", "expected"), [
        ({"UID": "1234"}, (1234, 1000)),
        ({"GID": "4321"}, (1000, 4321)),
        ({"UID": "1234", "GID": "4321"}, (1234, 4321)),
    ], ids=["uid", "gid", "both"])
    def test_the_uid_and_gid_build_args_set_its_ids(self, dash, tmp_path, build_args, expected):
        uid, gid, groups = _image_user(_build(dash, tmp_path, build_args))
        assert (uid, gid) == expected
        assert "dialout" in groups

    def test_pid_1_is_tini_running_adecwatts_with_help_by_default(self, image):
        _, program = _tini_program(image.entrypoint)
        assert posixpath.basename(program) == "adecwatts"
        assert image.cmd == ["--help"]

    def test_tini_is_installed_in_the_image(self, build):
        tini, _ = _tini_program(build.image.entrypoint)
        copied = [step for step in build.image.steps if step.keyword in ("COPY", "ADD")
                  and posixpath.join(step.workdir, _copy_parts(step.arguments)[2]) == tini]
        installed = [call for call in build.calls if "tini" in _apt_installs(call)]
        # Debian's tini package installs /usr/bin/tini (and tini-static).
        if tini in ("tini", "tini-static", "/usr/bin/tini", "/usr/bin/tini-static"):
            assert installed or copied, "tini is not installed"
        else:
            assert copied, f"{tini}: nothing puts it there"

    def test_the_adecwatts_command_is_the_synced_environment_s(self, build):
        assert "adecwatts" in PYPROJECT["project"]["scripts"]
        _, program = _tini_program(build.image.entrypoint)
        environment = _environment(_syncs(build)[-1])
        if program.startswith("/"):
            assert program == f"{environment}/bin/adecwatts"
        else:
            assert f"{environment}/bin" in build.image.env["PATH"].split(":"), (
                environment, build.image.env["PATH"])

    def test_relative_outputs_land_in_data(self, image):
        assert image.workdir == "/data"

    def test_the_package_is_synced_from_the_lock_not_editable_without_the_dev_group(self, build):
        for call in _syncs(build):
            values, flags, _ = _uv_words(call.argv)
            assert "--frozen" in flags or _truthy(call.env, "UV_FROZEN"), call.argv
            assert "--no-editable" in flags or _truthy(call.env, "UV_NO_EDITABLE"), call.argv
            assert ("--no-dev" in flags or "--no-default-groups" in flags
                    or "dev" in values.get("--no-group", []) or _truthy(call.env, "UV_NO_DEV")
                    ), call.argv
            assert not {"--dev", "--only-dev", "--all-groups", "--no-install-project"} & flags
            assert "dev" not in values.get("--group", []) and "--only-group" not in values

    def test_uv_downloads_no_python_and_asks_for_none_but_3_12(self, build):
        for call in _syncs(build):
            values, flags, _ = _uv_words(call.argv)
            assert ("--no-python-downloads" in flags
                    or call.env.get("UV_PYTHON_DOWNLOADS") in ("never", "manual")), (
                call.argv, call.env)
            requests = values.get("--python", []) + values.get("-p", [])
            requests += [call.env["UV_PYTHON"]] if "UV_PYTHON" in call.env else []
            for request in requests:
                assert re.search(r"3\.12(?![0-9])", request), request
        # An explicit install fetches a managed Python, which uv then prefers to the image's.
        installs = [call.argv for call in build.calls if call.command == "uv"
                    and _uv_words(call.argv)[2][:2] == ["python", "install"]]
        assert installs == []

    def test_the_sync_runs_where_the_lock_and_the_project_were_copied(self, build):
        for call in _syncs(build):
            project = _project(call)
            landed = _landed(build.image, call.position)
            assert {posixpath.join(project, "pyproject.toml"),
                    posixpath.join(project, "uv.lock")} <= landed, (project, landed)

    def test_the_package_s_sources_and_readme_are_there_for_the_sync_that_installs_it(
            self, build):
        # --no-editable builds a wheel: every module and the readme its metadata names.
        needed = (PYPROJECT["project"]["readme"], *_package_sources())
        assert {"README.md", "cli.py", "protocol/codec.py", "tools/pty_replay.py"} <= set(needed)
        call = _syncs(build)[-1]
        project = _project(call)
        landed = _landed(build.image, call.position, needed)
        assert [name for name in needed if posixpath.join(project, name) not in landed] == []

    def test_the_last_sync_installs_the_package_and_every_locked_dependency(self, build):
        values, flags, _ = _uv_words(_syncs(build)[-1].argv)
        assert not {"--no-install-project", "--no-install-workspace", "--no-install-local",
                    "--dry-run"} & flags, flags
        assert "--no-install-package" not in values, values

    def test_the_packages_accounts_and_environment_are_made_as_root(self, build):
        # apt-get and shadow's tools need root, and so does a sync into a root-owned copy
        # (COPY without --chown): moved after USER, the build fails.
        made = [call for call in build.calls
                if call.command in ("apt-get", "apt", "groupadd", "useradd", "usermod")]
        assert made, "no package or account is made"
        assert [(call.command, _user_at(build.image, call.position)) for call in made
                if _user_at(build.image, call.position) != "root"] == []
        for call in _syncs(build):
            user = _user_at(build.image, call.position)
            if user == "root":
                continue
            owners = {flag.partition("=")[2].partition(":")[0]
                      for step in build.image.steps
                      if step.position < call.position and step.keyword in ("COPY", "ADD")
                      for flag in _copy_parts(step.arguments)[0] if flag.startswith("--chown=")}
            assert user in owners, f"uv sync as {user} into a copy it does not own"

    def test_the_locked_runtime_dependencies_carry_no_test_tooling(self):
        lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text())
        packages = {package["name"]: package for package in lock["package"]}
        root = packages[PYPROJECT["project"]["name"]]
        # What --no-dev keeps out.
        assert "pytest" in {dep["name"] for dep in root["dev-dependencies"]["dev"]}
        closure: set[str] = set()
        pending = [dep["name"] for dep in root.get("dependencies", [])]
        while pending:
            name = pending.pop()
            if name not in closure:
                closure.add(name)
                pending += [dep["name"] for dep in packages[name].get("dependencies", [])]
        assert "pyserial" in closure
        assert closure.isdisjoint({"pytest", "ruff"}), closure

    def test_every_source_it_copies_is_in_the_build_context(self, ignore_rules):
        sources = [source for keyword, arguments in _dockerfile_instructions(DOCKERFILE.read_text())
                   if keyword in ("COPY", "ADD")
                   and not any(flag.startswith("--from") for flag in _copy_parts(arguments)[0])
                   for source in _copy_parts(arguments)[1]]
        assert sources
        context = _context_paths(ignore_rules)
        for source in map(posixpath.normpath, sources):
            if source == ".":
                continue
            assert not source.startswith(("/", "../")) and source != "..", source
            pattern = _docker_regex(source)
            assert any(pattern.match(path) for path in context), f"{source}: not in the context"


# --- .dockerignore, with Docker's matching rules -----------------------------------------


def _docker_regex(pattern: str) -> re.Pattern:
    """A cleaned .dockerignore pattern as Docker's patternmatcher compiles it."""
    regex, index = "^", 0
    while index < len(pattern):
        char = pattern[index]
        if char == "*":
            if pattern[index + 1:index + 2] == "*":
                index += 1
                if pattern[index + 1:index + 2] == "/":
                    index += 1
                regex += ".*" if index + 1 >= len(pattern) else "(.*/)?"
            else:
                regex += "[^/]*"
        elif char == "?":
            regex += "[^/]"
        elif char in ".+()|{}^$":
            regex += "\\" + char
        elif char == "\\":
            index += 1
            regex += "\\" + pattern[index] if index < len(pattern) else "\\\\"
        else:
            regex += char
        index += 1
    return re.compile(regex + "$", re.S)


def _ignore_rules(text: str) -> list[tuple[bool, re.Pattern]]:
    """(is an exception, pattern) per line, read as Docker's ignorefile.ReadAll reads them."""
    rules = []
    for number, line in enumerate(text.splitlines()):
        if number == 0:
            line = line.removeprefix("﻿")
        if line.startswith("#"):
            continue
        line = line.strip()
        if not line:
            continue
        exception = line.startswith("!")
        if exception:
            line = line[1:].strip()
        line = posixpath.normpath(line)  # Go's filepath.Clean
        if len(line) > 1 and line.startswith("/"):
            line = line.lstrip("/")
        rules.append((exception, _docker_regex(line)))
    return rules


def _excluded(rules: list[tuple[bool, re.Pattern]], path: str) -> bool:
    """patternmatcher's MatchesOrParentMatches: a path goes with its excluded parent."""
    parts = path.split("/")
    parents = ["/".join(parts[:count]) for count in range(1, len(parts))]
    excluded = False
    for exception, pattern in rules:
        if exception != excluded:
            continue
        if pattern.match(path) or any(pattern.match(parent) for parent in parents):
            excluded = not exception
    return excluded


def _context_paths(rules: list[tuple[bool, re.Pattern]]) -> list[str]:
    """The repository's files and directories the build context carries."""
    exceptions = any(exception for exception, _ in rules)
    paths: list[str] = []
    for directory, dirnames, filenames in os.walk(REPO_ROOT):
        relative = Path(directory).relative_to(REPO_ROOT).as_posix()
        prefix = "" if relative == "." else relative + "/"
        kept = []
        for name in dirnames:
            if not _excluded(rules, prefix + name):
                paths.append(prefix + name)
                kept.append(name)
            elif exceptions:
                kept.append(name)
        dirnames[:] = kept
        paths += [prefix + name for name in filenames if not _excluded(rules, prefix + name)]
    return paths


def _package_dirs() -> list[str]:
    """The source directory of every package pyproject.toml lists, from its package-dir."""
    setuptools = PYPROJECT["tool"]["setuptools"]
    roots = setuptools.get("package-dir", {})
    dirs = []
    for package in setuptools["packages"]:
        parts = package.split(".")
        for count in range(len(parts), -1, -1):
            key = ".".join(parts[:count])
            if key in roots or count == 0:
                dirs.append(posixpath.normpath(posixpath.join(roots.get(key, "."),
                                                              *parts[count:])))
                break
    return dirs


def _package_sources() -> list[str]:
    return sorted(path.relative_to(REPO_ROOT).as_posix()
                  for directory in _package_dirs()
                  for path in (REPO_ROOT / directory).glob("*.py"))


@pytest.fixture(scope="module")
def ignore_rules() -> list[tuple[bool, re.Pattern]]:
    assert DOCKERIGNORE.is_file()
    return _ignore_rules(DOCKERIGNORE.read_text())


LEFT_OUT = [
    ".git",  # a submodule's gitfile
    ".git/HEAD", ".git/objects/pack/pack-0a1b2c.pack",  # a clone's git directory
    ".venv", ".venv/bin/python", ".venv/lib/python3.12/site-packages/serial/__init__.py",
    "build", "build/lib/adecwatts/cli.py",
    "adecwatts.egg-info", "adecwatts.egg-info/PKG-INFO", "adecwatts.egg-info/SOURCES.txt",
    ".pytest_cache", ".pytest_cache/v/cache/nodeids",
    ".ruff_cache", ".ruff_cache/0.6.9/1234567890",
    "tests", "tests/test_adecwatts_cli.py", "tests/conftest.py", "tests/data/README.md",
    "tests/data/bench_cut_34855.bin", "tests/__pycache__/conftest.cpython-312-pytest-8.3.pyc",
    "capture.bin", "capture-2.bin",
    ".claude", ".claude/settings.local.json", ".claude/settings.json",
    "CLAUDE.md",
    # Local notes, at any depth: *handoff*.md and *.private.*.
    "handoff.md", "notes-handoff-2.md", "docs/x-handoff.md", "docs/a/b/handoff-notes.md",
    "site.private.toml", "examples/site.private.toml", "docs/notes.private.md",
    "docs/a/b/c.private.txt",
    *[posixpath.normpath(posixpath.join(directory, "__pycache__"))
      for directory in _package_dirs()],
    *[posixpath.normpath(posixpath.join(directory, "__pycache__", "x.cpython-312.pyc"))
      for directory in _package_dirs()],
]


class TestDockerignore:
    """.dockerignore: what the build context (the repository root) leaves out."""

    def test_the_matcher_follows_docker_s_documented_rules(self):
        # The examples of Docker's build-context documentation (.dockerignore files).
        rules = _ignore_rules("# comment\n*/temp*\n*/*/temp*\ntemp?\n")
        assert _excluded(rules, "somedir/temporary.txt")
        assert _excluded(rules, "somedir/temp")
        assert _excluded(rules, "somedir/temp/inside.txt")
        assert _excluded(rules, "somedir/subdir/temporary.txt")
        assert _excluded(rules, "tempa") and _excluded(rules, "tempb")
        assert not _excluded(rules, "temporary.txt")
        assert not _excluded(rules, "# comment")
        rules = _ignore_rules("**/*.go\n")
        assert _excluded(rules, "main.go") and _excluded(rules, "a/b/c.go")
        assert not _excluded(rules, "a/go")
        rules = _ignore_rules("*.md\n!README.md\n")
        assert _excluded(rules, "CHANGES.md") and not _excluded(rules, "README.md")
        assert not _excluded(rules, "docs/guide.md")  # below the root, still included
        rules = _ignore_rules("*.md\n!README*.md\nREADME-secret.md\n")
        assert not _excluded(rules, "README.md") and not _excluded(rules, "README-x.md")
        assert _excluded(rules, "README-secret.md") and _excluded(rules, "CHANGES.md")
        rules = _ignore_rules("*.md\nREADME-secret.md\n!README*.md\n")
        assert not _excluded(rules, "README-secret.md")
        # /foo/bar and foo/bar both exclude bar in foo; a trailing slash is cleaned away.
        rules = _ignore_rules("/build/\n")
        assert _excluded(rules, "build") and _excluded(rules, "build/lib/x.py")
        assert not _excluded(rules, "src/build")

    def test_it_is_the_ignore_file_of_the_build(self):
        assert DOCKERIGNORE.is_file()
        # BuildKit would prefer <Dockerfile>.dockerignore beside the Dockerfile.
        assert not (DOCKER_DIR / "Dockerfile.dockerignore").exists()

    @pytest.mark.parametrize("path", LEFT_OUT)
    def test_the_context_leaves_it_out(self, ignore_rules, path):
        assert _excluded(ignore_rules, path)

    @pytest.mark.parametrize("path", ["out/capture.bin", "examples/bench_cut.bin",
                                      "examples/captures/run/capture.bin"])
    def test_a_capture_below_the_root_is_left_out_too(self, ignore_rules, path):
        # A capture saved beside the examples or in a scratch out/, at any depth.
        assert _excluded(ignore_rules, path)

    @pytest.mark.parametrize("path", [
        "docs/protocol.md", "docs/configuration.md", "README.md",
        "handoff.py", "protocol/handoff.py",  # handoff, but not a .md
        "docs/handoff.txt", "docs/handoff.md.txt",
        "private.toml", "docs/privatenotes.md", "examples/site.private",  # no .private. infix
        "examples/site-private.toml",
    ])
    def test_a_name_that_only_looks_like_a_local_note_goes_in(self, ignore_rules, path):
        # *handoff*.md needs the .md ending; *.private.* needs a dot on both sides.
        assert not _excluded(ignore_rules, path)

    def test_the_context_carries_the_package_its_metadata_and_its_lock(self, ignore_rules):
        readme = PYPROJECT["project"]["readme"]
        assert isinstance(readme, str)
        needed = ["pyproject.toml", "uv.lock", readme, *_package_sources()]
        assert {"__init__.py", "cli.py", "protocol/codec.py", "tools/pty_replay.py"} <= set(needed)
        assert [path for path in needed if _excluded(ignore_rules, path)] == []
