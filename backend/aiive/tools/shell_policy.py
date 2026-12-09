"""Classify Shell effects for policy and trust decisions."""
from __future__ import annotations

import ntpath
import posixpath
import re
import shlex
from dataclasses import dataclass

SHELL_CAPABILITY_ID = "run_shell"
SHELL_CAPABILITIES = frozenset({SHELL_CAPABILITY_ID, "desktop_exec"})

# 只读命令白名单：仅读取文件/进程/系统信息，不写盘、不发起网络连接。
READ_ONLY_COMMANDS: frozenset[str] = frozenset({
    "ls", "cat", "head", "tail", "wc", "pwd", "echo", "printf", "date", "whoami",
    "id", "uname", "df", "du", "stat", "file", "sort", "uniq", "cut", "tr", "grep",
    "rg", "basename", "dirname", "realpath", "readlink", "which", "ps", "tree", "type", "dir",
    "cmp", "sha256sum", "sha1sum", "md5sum",
    # git 需再按子命令细分（见 _git_read_only），只有列举/查看类放行。
    "git",
})

# 会访问网络的命令：仅用于信任审批分类，不再作为任务级网络白名单。
NETWORK_COMMANDS: frozenset[str] = frozenset({
    "curl", "wget", "nc", "netcat", "ncat", "ssh", "scp", "sftp", "rsync",
    "ping", "dig", "nslookup", "host", "telnet", "ftp",
})

GIT_READ_ONLY_SUBCOMMANDS: frozenset[str] = frozenset({
    "status", "log", "diff", "show", "rev-parse", "describe", "blame", "ls-files",
    "ls-tree", "shortlog", "reflog", "grep",
})
_GIT_BRANCH_LIST_FLAGS = frozenset({"-l", "--list", "-a", "--all", "-r", "--remotes", "-v", "-vv", "--show-current"})
_GIT_REMOTE_LIST_FLAGS = frozenset({"-v", "--verbose"})

FILE_COMMANDS = frozenset({
    "touch", "mkdir", "rmdir", "rm", "cp", "mv", "ln", "unlink", "truncate",
    "tee", "chmod", "chown", "chgrp", "install", "cmp", "diff", "find",
    "md", "rd", "del", "erase", "copy", "move", "ren",
    "rename", "mklink",
})
_SEPARATORS = frozenset({";", "&", "&&", "||", "|", "|&", "\n"})
_REDIRECTIONS = frozenset({">", ">>", "<", "<>", ">&", "<&", "&>", "&>>", ">|"})
_WORD = re.compile(r"""(?:'[^']*'|"(?:\\.|[^"\\])*"|\\[\s\S]|[^\s'";&|<>\\])+""")
_WINDOWS_WORD = re.compile(r"""(?:'[^']*'|"[^"]*"|[^\s'";&|<>])+""")
_OPERATOR = re.compile(r"(?:[0-9]+(?=[<>]))?(?:<<<|<<-|<<|&>>|&>|>>|<>|>&|<&|>\||[<>])|&&|\|\||\|&|[;&|\n]")
# These options can execute programs or write output even under a normally read-only command.
_READER_EFFECTS = {
    "rg": ("--pre", "--follow", "-L"),
    "grep": ("--dereference-recursive", "-R"),
    "sort": ("--output", "--compress-program"),
    "git": ("--output", "--ext-diff", "--textconv", "--open-files-in-pager", "--paginate", "-O"),
    "file": ("-C", "--compile"),
    "sha256sum": ("-c", "--check"),
    "sha1sum": ("-c", "--check"),
    "md5sum": ("-c", "--check"),
}


@dataclass(frozen=True)
class ShellVerdict:
    read_only: bool
    uses_network: bool
    reason: str
    file_only: bool = False
    project_command: bool = False


@dataclass(frozen=True)
class _Command:
    words: list[str]
    redirects: list[tuple[str, str]]
    separator: str


def _commands(command: str, *, windows_shell: bool, allow_read_globs: bool = False) -> tuple[list[_Command], bool]:
    parts: list[_Command] = []
    words: list[str] = []
    redirects: list[tuple[str, str]] = []
    pending = ""
    dynamic = False
    index = 0
    while index < len(command):
        if command[index] in " \t\r":
            index += 1
            continue
        if match := _OPERATOR.match(command, index):
            op = match[0].lstrip("0123456789")
            if pending:
                return parts, True
            if op in _SEPARATORS:
                parts.append(_Command(words, redirects, op))
                words, redirects = [], []
                dynamic |= op == "&"
            else:
                pending = op
                dynamic |= op not in _REDIRECTIONS
        elif match := (_WINDOWS_WORD if windows_shell else _WORD).match(command, index):
            raw = match[0]
            if raw.startswith("#"):
                return parts + [_Command(words, redirects, "")], True
            lexer = shlex.shlex(raw, posix=True)
            lexer.whitespace_split, lexer.commenters = True, ""
            if windows_shell:
                lexer.escape = ""
            word = next(iter(lexer), "")
            unquoted = re.sub(r"""'[^']*'|"(?:\\.|[^"\\])*"|\\[\s\S]""", "", raw)
            expandable = re.sub(r"""("(?:\\.|[^"\\])*")|'[^']*'|\\[\s\S]""",
                                lambda m: m[1] or "", raw)
            patterns = r"[(){}!]|^~" if allow_read_globs else r"[(){}*!?\[\]]|^~"
            dynamic |= bool(re.search(r"[$`]", expandable) or re.search(patterns, unquoted)
                            or "\\\n" in raw or (windows_shell and re.search(r"[%^!]", raw)))
            if pending:
                redirects.append((pending, word))
                pending = ""
            else:
                words.append(word)
        else:
            return parts, True
        index = match.end()
    parts.append(_Command(words, redirects, ""))
    return parts, dynamic or bool(pending)


def classify_shell_command(command: str, *, windows_shell: bool = False) -> ShellVerdict:
    """Recognize scoped file commands, including pipelines and file redirects."""
    parts, dynamic = _commands(command.strip(), windows_shell=windows_shell, allow_read_globs=True)
    if not any(part.words or part.redirects for part in parts) and not dynamic:
        return ShellVerdict(False, False, "empty_command")
    project_command = len(parts) == 1 and not parts[0].redirects and _project_command(parts[0].words)
    file_only = True
    read_only = all(
        op == "<" or op in {"<&", ">&"} and (target.isdecimal() or target == "-")
        for part in parts for op, target in part.redirects
    )
    uses_network = False
    for part in parts:
        if not part.words:
            continue
        command_name = part.words[0].replace("\\", "/").casefold()
        executable = posixpath.basename(command_name)
        args = part.words[1:]
        _, opaque, expressions = _operands(executable, args, windows_shell=windows_shell)
        dynamic |= opaque and not project_command
        network = executable in NETWORK_COMMANDS or executable == "npx" or (
            executable == "npm" and any(a in {"install", "i", "ci", "exec", "view", "info", "search", "publish", "update", "add"} for a in args)
        ) or (
            executable == "git" and any(a in {"clone", "fetch", "pull", "push", "ls-remote"} for a in args)
        )
        uses_network |= network
        reader = executable in READ_ONLY_COMMANDS and (
            executable != "git" or _git_read_only(args)
        ) and not any(
            arg == option or arg.startswith(option + "=") or (
                option.startswith("-") and not option.startswith("--") and arg.startswith(option)
            )
            for arg in args for option in _READER_EFFECTS.get(executable, ())
        )
        file_command = executable in FILE_COMMANDS and (
            executable != "find" or not any(arg in {"-exec", "-execdir", "-ok", "-okdir"} for arg in args)
        )
        if executable == "sed":
            file_command = bool(expressions) and all(_safe_sed(expr) for expr in expressions)
            reader = file_command and not any(a.startswith("--in-place") or re.match(r"^-[nErusz]*i", a) for a in args)
        if executable == "sort":
            file_command = not any(arg.startswith("--compress") for arg in args)
            reader &= not any(
                arg.startswith(("--out", "--compress")) or (arg.startswith("-") and not arg.startswith("--") and "o" in arg)
                for arg in args
            )
        if command_name != executable:
            reader = file_command = False
        read_only &= reader
        file_only &= (reader or file_command)
    if dynamic:
        return ShellVerdict(False, uses_network, "dynamic_path_requires_approval")
    if file_only and read_only:
        return ShellVerdict(True, False, "read_only_command", file_only=True)
    if project_command and not dynamic:
        return ShellVerdict(False, uses_network, "project_test_or_build", project_command=True)
    if file_only:
        return ShellVerdict(False, False, "filesystem_command", file_only=True)
    return ShellVerdict(False, uses_network, "unclassified_command_requires_approval")


def _project_command(words: list[str]) -> bool:
    if not words or any(re.search(r"[*?\[\]]", word) for word in words):
        return False
    executable, *args = words
    if executable in {"python", "python3", "python.exe"} and args[:2] == ["-m", "pytest"]:
        executable, args = "pytest", args[2:]
    if executable == "pytest":
        return all(arg in {"-q", "-v", "-x", "--verbose", "--quiet", "--tb=short", "--disable-warnings"}
                   or (not arg.startswith("-") and "=" not in arg) for arg in args)
    return (executable in {"npm", "pnpm", "yarn"} and args in (["test"], ["run", "test"], ["run", "build"])
            or executable == "make" and args in (["test"], ["build"]))


def _git_read_only(args: list[str]) -> bool:
    """git 只放行明确只读的子命令；branch/remote 仅放行列举形式。"""
    if not args:
        return False
    subcommand = args[0].casefold()
    rest = args[1:]
    if subcommand in GIT_READ_ONLY_SUBCOMMANDS:
        return True
    if subcommand == "branch":
        return all(flag in _GIT_BRANCH_LIST_FLAGS for flag in rest)
    if subcommand == "remote":
        return all(flag in _GIT_REMOTE_LIST_FLAGS for flag in rest)
    return False


def _safe_sed(expression: str) -> bool:
    address = r"(?:/(?:\\.|[^/\\])*/|\d+|\$)"
    if re.fullmatch(rf"(?:{address}(?:,{address})?)?[pPdD=]", expression):
        return True
    if len(expression) > 1 and expression[0] == "s" and expression[1] in "/|#":
        fields = re.split(r"(?<!\\)" + re.escape(expression[1]), expression)
        return len(fields) == 4 and bool(re.fullmatch(r"[gIp0-9]*", fields[-1]))
    return False


# Each value is consumed according to the option's semantics, including attached values.
_PATTERN_OPTIONS = {
    "-e": "expression", "--regexp": "expression", "--expression": "expression",
    "-f": "path", "--file": "path",
    "-A": "value", "-B": "value", "-C": "value", "-m": "value",
    "--after-context": "value", "--before-context": "value", "--context": "value",
    "--max-count": "value", "--glob": "value", "-g": "value", "--type": "value",
    "--type-not": "value", "-t": "value", "-T": "value", "--encoding": "value",
    "--ignore-file": "path", "--pre": "opaque", "--pre-glob": "value",
    "--include": "value", "--exclude": "value", "--exclude-dir": "value",
    "--exclude-from": "path", "--color": "value", "--colour": "value",
    "--max-depth": "value", "--max-filesize": "value", "--sort": "value", "--sortr": "value",
}
_PATH_OPTIONS = {
    "curl": {"-o", "--output", "-D", "--dump-header", "-K", "--config", "-T", "--upload-file",
             "-b", "--cookie", "-c", "--cookie-jar", "--cacert", "--capath", "-E", "--cert",
             "--key", "--netrc-file", "--trace", "--trace-ascii", "--output-dir", "--libcurl",
             "--etag-save", "--etag-compare", "--alt-svc", "--hsts", "--proxy-key", "--proxy-cert",
             "--proxy-cacert", "--proxy-capath", "--crlfile", "--proxy-crlfile"},
    "git": {"-C", "-O", "--git-dir", "--work-tree", "--output", "--pathspec-from-file", "--exclude-from",
            "--separate-git-dir", "--reference", "--reference-if-able"},
    "npm": {"--prefix", "--cache", "--userconfig", "--globalconfig"},
    "sort": {"-o", "--output", "--files0-from", "-T", "--temporary-directory"},
    "file": {"-f", "--files-from", "-m", "--magic-file"},
    "rg": {"--ignore-file"},
    "cp": {"-t", "--target-directory"},
    "mv": {"-t", "--target-directory"},
    "ln": {"-t", "--target-directory"},
}
_CURL_FILE_VALUES = {"-w", "--write-out", "-d", "--data", "--data-ascii", "--data-binary", "--data-urlencode",
                     "-F", "--form", "-H", "--header", "--json", "--proxy-header"}
_FORCED_COMPLEX = {"find", "awk", "gawk", "mawk", "python", "python3", "python.exe", "node", "node.exe"}


def _operands(exe: str, args: list[str], *, windows_shell: bool) -> tuple[list[str], bool, list[str]]:
    paths: list[str] = []
    expressions: list[str] = []
    positional: list[str] = []
    opaque = exe in _FORCED_COMPLEX
    is_awk = exe in {"awk", "gawk", "mawk"}
    pattern_command = is_awk or exe in {"sed", "grep", "rg"}
    pattern_options = {**_PATTERN_OPTIONS, "-F": "value", "-v": "value", "--assign": "value",
                       "--field-separator": "value"} if is_awk else _PATTERN_OPTIONS
    options = True
    pattern_file = False
    index = 0
    while index < len(args):
        arg = args[index]
        index += 1
        if options and arg == "--":
            options = False
            continue
        if not options or not arg.startswith("-") or arg == "-":
            if not (windows_shell and _CMD_FILE_SWITCHES.fullmatch(arg)):
                positional.append(arg)
            continue
        key, equal, value = arg.partition("=") if arg.startswith("--") else (arg, "", "")
        keys = _PATH_OPTIONS.get(exe, set())
        if not arg.startswith("--") and len(arg) > 2:
            # grep -nePATTERN and curl -oFILE consume the rest of the same word.
            flags = (set(pattern_options) & {"-e", "-f", "-A", "-B", "-C", "-m", "-g", "-t", "-T", "-F", "-v"}
                     if pattern_command else keys | (_CURL_FILE_VALUES if exe == "curl" else set()))
            for offset in range(1, len(arg)):
                if "-" + arg[offset] in flags:
                    key, equal, value = "-" + arg[offset], "=", arg[offset + 1:]
                    break
                if not pattern_command:
                    break
        kind = ("path" if key in keys else pattern_options.get(key, "") if pattern_command
                else "file_value" if exe == "curl" and key in _CURL_FILE_VALUES else "")
        if exe in {"python", "python3", "python.exe", "node", "node.exe"} and key in {
            "-c", "-m", "-e", "--eval", "-p", "--print",
        }:
            # Remaining operands belong to the program/module, not the interpreter.
            return paths, True, expressions
        if exe == "git" and key in {"-c", "--config-env", "--exec-path"}:
            opaque = True
            if not equal:
                index += 1
            continue
        if not kind:
            if pattern_command and key.startswith("--") and key not in {
                "--files", "--files-with-matches", "--files-without-match", "--count", "--count-matches",
                "--no-filename", "--with-filename", "--line-number", "--no-line-number", "--fixed-strings",
                "--ignore-case", "--case-sensitive", "--smart-case", "--invert-match", "--extended-regexp",
                "--no-config", "--hidden", "--no-ignore", "--word-regexp", "--line-regexp", "--recursive",
                "--quiet", "--silent", "--in-place", "--regexp-extended", "--null-data", "--text",
            }:
                opaque = True
            continue
        if not value and (not equal or not arg.startswith("--")):
            if index == len(args):
                opaque = True
                break
            value = args[index]
            index += 1
        if kind == "path":
            if exe != "curl" or key != "-b" and key != "--cookie" or "=" not in value:
                paths.append(value)
            pattern_file |= pattern_command and key in {"-f", "--file"}
            opaque |= (exe == "sed" and pattern_file) or (exe == "curl" and key in {"-K", "--config"})
        elif kind == "expression":
            expressions.append(value)
        elif kind == "file_value":
            if value.startswith("@") or (key in {"-F", "--form", "--data-urlencode"} and re.search(r"[=@<](@|<)?", value)):
                match = re.search(r"(?:^|=)[@<]([^;]+)|^.*?@([^;]+)", value)
                if match:
                    paths.append(match[1] or match[2])
            opaque |= key in {"-F", "--form"}
        elif kind == "opaque":
            opaque = True
    if pattern_command:
        files_mode = exe == "rg" and "--files" in args
        if not expressions and not pattern_file and positional and not files_mode:
            expressions.append(positional.pop(0))
        paths.extend(path for path in positional if not is_awk or not re.match(r"^[A-Za-z_][A-Za-z_0-9]*=", path))
        if exe == "sed":
            opaque |= any(not _safe_sed(expr) for expr in expressions)
    elif exe == "git":
        # Operands after -- are pathspecs. A rev:path reads from Git objects.
        if "--" in args:
            paths.extend(args[args.index("--") + 1:])
        before_separator = args[:args.index("--")] if "--" in args else args
        if positional:
            subcommand = positional[0]
            if subcommand == "grep":
                # The first bare operand is the pattern unless an explicit -e/-f supplied it.
                grep_args = args[args.index("grep") + 1:]
                for flag in ("-f", "--file"):
                    if flag in grep_args and grep_args.index(flag) + 1 < len(grep_args):
                        paths.append(grep_args[grep_args.index(flag) + 1])
            elif subcommand in {"fetch", "pull", "push", "ls-remote"}:
                # These may name a local repository as well as a configured remote.
                paths.extend(arg.removeprefix("file://") for arg in positional[1:]
                             if arg.startswith(("/", "./", "../", "file://")))
            elif subcommand in {"add", "rm", "mv", "restore", "status", "ls-files", "diff", "log", "show", "blame", "grep"}:
                paths.extend(p for p in positional[1:] if p in before_separator and (
                    subcommand in {"add", "rm", "mv", "restore", "status", "ls-files"} or p.startswith(("/", "./", "../", "\\")) or ntpath.splitdrive(p)[0]
                ))
            elif subcommand == "clone":
                paths.extend(p for p in positional[1:] if not re.match(r"(?:\w+://|[^/]+@[^:]+:)", p))
            elif subcommand not in {"branch", "remote", "rev-parse", "describe", "ls-tree", "shortlog", "reflog", "fetch", "pull", "push", "ls-remote"}:
                opaque = True
    elif exe in {"npm", "npx"}:
        if positional and positional[0] in {"install", "i", "add", "pack"}:
            paths.extend(p.removeprefix("file:") for p in positional[1:]
                         if p.startswith(("file:", "./", "../", "/", "\\")) or ntpath.splitdrive(p)[0])
        opaque |= exe == "npx" or bool(positional and positional[0] in {"exec", "run", "run-script"})
    elif exe in _FORCED_COMPLEX - {"find"}:
        paths.extend(positional[:1])
    elif exe == "find":
        paths.extend(positional[:1])
        for i, arg in enumerate(args[:-1]):
            if arg in {"-newer", "-anewer", "-cnewer", "-samefile", "-fprint", "-fprint0", "-fprintf", "-files0-from"}:
                paths.append(args[i + 1])
    elif exe in READ_ONLY_COMMANDS | FILE_COMMANDS | {"cd"} and exe not in {
        "echo", "printf", "date", "whoami", "id", "uname", "pwd", "ps", "tr", "which", "type",
    }:
        paths.extend(positional[1:] if exe in {"chmod", "chown", "chgrp"} else positional)
    elif exe not in READ_ONLY_COMMANDS | NETWORK_COMMANDS:
        opaque = True
    return paths, opaque, expressions


_CMD_FILE_SWITCHES = re.compile(r"/(?:-?y|[abdefpqsvw]|a:[-a-z]+|a[dh]|o:[-a-z]+)$", re.IGNORECASE)
