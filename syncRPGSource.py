#!/usr/bin/env python3

"""
Program: iSeries source sync: download source file members via FTP into a local directory.
 Name: Andrew Dixon            File: syncRPGSource.py
 Date: 4 Mar 2026
Notes:

 Configuration: INI file (--config path). Prompts for username and password.

 [source_files] lists each source file to pull and its full record length (one per line).
 Script creates output_directory and one subdir per source file. Uses IFS path format (NAMEFMT 1).
 Optional [connection] ssh_key_path enables SOURCE_TYPE lookup over SSH (stock Qshell db2).
 Run from WSL recommended if Windows FTP authentication is problematic.
"""

from __future__ import annotations

import re
import sys
import getpass
import argparse
import configparser
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, override

# Optional: use ftplib (stdlib)
try:
  from ftplib import FTP

except ImportError:
  FTP = None  # type: ignore[misc, assignment]


# Source file name (or suffix) -> extension when iSeries type is not available
SOURCE_FILE_EXTENSION_MAP = [
  (re.compile(r'SQLRPGLE$', re.I), '.sqlrpgle'),
  (re.compile(r'RPGLESRC$', re.I), '.rpgle'),
  (re.compile(r'RPGLE$', re.I), '.rpgle'),
  (re.compile(r'QRPGLESRC$', re.I), '.rpgle'),
  (re.compile(r'QSQLRPGLE$', re.I), '.sqlrpgle'),
  (re.compile(r'CL(E)?SRC$', re.I), '.clle'),
  (re.compile(r'QCLSRC$', re.I), '.clle'),
  (re.compile(r'DDS(SRC)?$', re.I), '.dds'),
  (re.compile(r'QDDS(SRC)?$', re.I), '.dds'),
  (re.compile(r'DDL(SRC)?$', re.I), '.ddl'),
  (re.compile(r'QDDL(SRC)?$', re.I), '.ddl'),
  (re.compile(r'TXT(SRC)?$', re.I), '.txt'),
  (re.compile(r'SRC$', re.I), '.rpgle'),  # generic SRC fallback
]

DEFAULT_EXTENSION = '.rpgle'
# IBM i member names: 1–10 chars, alphanumeric and common safe chars
_VALID_MEMBER_RE = re.compile(r'^[A-Za-z0-9_@#$\-\.]{1,10}$')
# IBM i object names used in SQL literals (library / file / ASP group)
_VALID_IBM_NAME_RE = re.compile(r'^[A-Za-z0-9$#@_]{1,10}$')
# Stock IBM i: Qshell db2 lives under /usr/bin (not a PASE binary at /QOpenSys/...).
_SSH_QSH_PATH = '/QOpenSys/usr/bin/qsh'


def extension_for_source_file(source_file_name: str) -> str:
  """Return file extension for a given source file name (e.g. QRPGLESRC -> .rpgle)."""

  for pattern, ext in SOURCE_FILE_EXTENSION_MAP:
    if pattern.search(source_file_name):
      return ext

  return DEFAULT_EXTENSION


# Registry: descriptor (e.g. '.dds') -> (member_name: str) -> extension str.
# When a source file's descriptor is in this registry, extension is chosen from member name.
MEMBER_EXTENSION_HANDLERS: dict[str, Callable[[str], str]] = {}


def _extension_for_dds_member(member_name: str) -> str:
  """Return extension for a DDS member based on last two characters (case-insensitive)."""

  if not member_name:
    return '.dds'

  name = member_name.upper()

  if len(name) >= 2:
    last_two = name[-2:]

    if last_two == '_T':
      return '.sqltbl'

    if last_two == '_X':
      return '.sqlidx'

    if last_two == 'FM':
      return '.dspf'

    if last_two[0] == 'V' and last_two[1].isalnum():
      return '.sqlview'

    if last_two[0] == 'L' and last_two[1].isalnum():
      return '.lf'

  return '.pf'


MEMBER_EXTENSION_HANDLERS['.dds'] = _extension_for_dds_member


@dataclass
class Config:
  host: str
  port: int
  ssh_key_path: str
  ssh_port: int
  library: str
  iasp_prefix: str
  encoding: str
  output_directory: str
  source_files: list[tuple[str, int, str | None]]


class CaseConfigParser(configparser.ConfigParser):
  @override
  def optionxform(self, optionstr: str) -> str:
    return optionstr


def extension_for_member(descriptor: str, member_name: str) -> str:
  """Return file extension for a member. If descriptor has member-name rules, use them; else use descriptor."""

  handler = MEMBER_EXTENSION_HANDLERS.get(descriptor)
  if handler is not None:
    return handler(member_name)

  return descriptor


def extension_from_source_type(source_type: str) -> str | None:
  """Map IBM i SOURCE_TYPE to a local extension, or None when blank/*NONE."""

  text = (source_type or '').strip()
  if not text or text.upper() == '*NONE':
    return None

  return '.' + text.lower()


def resolve_ssh_key_path(ssh_key_path: str) -> tuple[Path | None, str | None]:
  """Return (key_path, warning). Missing/blank path disables SSH; bad path soft-skips with warning."""

  raw = (ssh_key_path or '').strip()
  if not raw:
    return None, None

  # configparser keeps quotes literal; strip accidental quoting from INI values
  if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in {'"', "'"}:
    raw = raw[1:-1].strip()

  if not raw:
    return None, None

  key_path = Path(raw).expanduser()
  try:
    key_path = key_path.resolve(strict=False)

  except OSError:
    pass

  if not key_path.is_file():
    return None, (
      f'SSH key path not readable ({raw} -> {key_path}); '
      'falling back to extension heuristics.'
    )

  return key_path, None


def _parse_member_type_lines(stdout: str) -> tuple[dict[str, str], int | None]:
  """Parse db2 lines shaped like MEMBER|TYPE|AVGROWSIZE.

  Returns (member->SOURCE_TYPE map, data record length) where data length is
  AVGROWSIZE - 12 when a valid full row size is present.
  """

  result: dict[str, str] = {}
  full_row_size: int | None = None
  skip_names = {
    'SYSTEM_TABLE_MEMBER',
    'MEMBER',
    'NAME',
  }

  for line in (stdout or '').splitlines():
    line = line.strip()

    if not line or '|' not in line:
      continue

    if set(line) <= {'-', '+', '|', ' '}:
      continue

    upper = line.upper()
    if 'RECORD(S) SELECTED' in upper or 'ROWS SELECTED' in upper:
      continue

    parts = [part.strip() for part in line.split('|')]
    if len(parts) < 2:
      continue

    member = parts[0]
    src_type = parts[1].split()[0] if parts[1] else ''

    if not member or member.upper() in skip_names:
      continue

    if not _VALID_MEMBER_RE.match(member):
      continue

    if src_type and src_type.upper() != '*NONE' and re.match(r'^[A-Za-z0-9_]+$', src_type):
      result[member.upper()] = src_type.upper()

    if full_row_size is None and len(parts) >= 3:
      size_token = parts[2].split()[0] if parts[2] else ''

      if size_token.isdigit():
        size = int(size_token)

        if size > 12:
          full_row_size = size

  data_length = (full_row_size - 12) if full_row_size is not None else None

  return result, data_length


def fetch_member_types(
  cfg: Config,
  username: str,
  source_file: str,
  ssh_key: Path,
) -> tuple[dict[str, str], int | None]:
  """Query SOURCE_TYPE and AVGROWSIZE via SSH + stock Qshell db2.

  Returns (type_map, data_record_length). On failure returns ({}, None) after warning.
  """

  library = (cfg.library or '').strip().upper()
  source_file = (source_file or '').strip().upper()
  iasp = (cfg.iasp_prefix or '').strip().upper()

  if not _VALID_IBM_NAME_RE.match(library) or not _VALID_IBM_NAME_RE.match(source_file):
    print(
      f'  Skip SSH types for {source_file}: invalid library/file name for SQL.',
      file=sys.stderr,
    )

    return {}, None

  if iasp and not _VALID_IBM_NAME_RE.match(iasp):
    print(
      f'  Skip SSH types for {source_file}: invalid iasp_prefix for SQL.',
      file=sys.stderr,
    )

    return {}, None

  ssh_bin = shutil.which('ssh')
  if not ssh_bin:
    print(
      '  SSH client not found on PATH; falling back to extension heuristics.',
      file=sys.stderr,
    )

    return {}, None

  # Use a quoted '|' separator. (CHAR(124) on Db2 for i stringifies the integer.)
  select_sql = (
    "SELECT RTRIM(SYSTEM_TABLE_MEMBER) CONCAT '|' "
    "CONCAT RTRIM(CAST(SOURCE_TYPE AS VARCHAR(10))) CONCAT '|' "
    'CONCAT TRIM(CHAR(AVGROWSIZE)) '
    'FROM QSYS2.SYSPARTITIONSTAT '
    f"WHERE SYSTEM_TABLE_SCHEMA = '{library}' "
    f"AND SYSTEM_TABLE_NAME = '{source_file}' "
    'AND SOURCE_TYPE IS NOT NULL '
    'AND LENGTH(RTRIM(SYSTEM_TABLE_MEMBER)) > 0'
  )

  if iasp:
    remote_sql = f'SET CURRENT ASP GROUP {iasp}; {select_sql};'

  else:
    remote_sql = f'{select_sql};'

  # Invoke Qshell db2 via qsh -c (portable). POSIX-quote for the remote shell.
  db2_cmd = f'db2 -t "{remote_sql}"'
  remote_cmd = f'{_SSH_QSH_PATH} -c {shlex.quote(db2_cmd)}'
  argv = [
    ssh_bin,
    '-p',
    str(cfg.ssh_port),
    '-i',
    str(ssh_key),
    '-o',
    'BatchMode=yes',
    '-o',
    'IdentitiesOnly=yes',
    f'{username}@{cfg.host}',
    remote_cmd,
  ]

  try:
    completed = subprocess.run(
      argv,
      check=False,
      capture_output=True,
      text=True,
      encoding='utf-8',
      errors='replace',
      timeout=120,
    )

  except (OSError, subprocess.TimeoutExpired) as exc:
    print(
      f'  SSH type query failed for {source_file}: {exc}; '
      'falling back to extension heuristics.',
      file=sys.stderr,
    )

    return {}, None

  if completed.returncode != 0:
    err = (completed.stderr or completed.stdout or '').strip()
    detail = err.splitlines()[0] if err else f'exit {completed.returncode}'
    print(
      f'  SSH type query failed for {source_file}: {detail}; '
      'falling back to extension heuristics.',
      file=sys.stderr,
    )

    return {}, None

  return _parse_member_type_lines(completed.stdout or '')


def _source_to_lines(text: str, record_length: int) -> list[str]:
  """Split decoded source into lines using fixed record_length (no newlines on IBM i)."""

  text = text.replace('\r\n', '\n').replace('\r', '\n')

  if '\n' in text:
    return [ln for ln in text.split('\n')]

  if record_length <= 0:
    record_length = 100

  return [text[i : i + record_length] for i in range(0, len(text), record_length)]


def load_config(config_path: Path) -> Config:
  """Load and validate config."""

  if not config_path.is_file():
    raise FileNotFoundError(f'Config file not found: {config_path}')

  parser = CaseConfigParser()
  parser.read(config_path, encoding='utf-8')

  connection = parser['connection'] if parser.has_section('connection') else {}
  source = parser['source'] if parser.has_section('source') else {}
  destination = parser['destination'] if parser.has_section('destination') else {}
  source_files_section = parser['source_files'] if parser.has_section('source_files') else {}

  ssh_port_raw = (connection.get('ssh_port') or '22').strip() or '22'

  try:
    ssh_port = int(ssh_port_raw)

  except ValueError:
    ssh_port = 22

  cfg = Config(
    host=(connection.get('host') or '').strip(),
    port=int((connection.get('port') or '21').strip()),
    ssh_key_path=(connection.get('ssh_key_path') or '').strip(),
    ssh_port=ssh_port,
    library=(source.get('library') or '').strip(),
    iasp_prefix=(source.get('iasp_prefix') or '').strip(),
    encoding=(source.get('encoding') or 'cp037').strip().lower(),
    output_directory=(destination.get('output_directory') or '').strip(),
    source_files=[],
  )

  # [source_files]: key = source file name, value = "full_record_length" or "full_record_length, extension" (e.g. "112, .rpgle")
  for name, value in source_files_section.items():
    name = (name or '').strip()

    if not name or name.startswith(';'):
      continue

    parts = [p.strip() for p in (value or '112').split(',', 1)]

    try:
      data_length = int(parts[0] or '112') - 12

    except ValueError:
      data_length = 100

    ext = (parts[1].strip()) if len(parts) > 1 and parts[1] else None
    if ext and not ext.startswith('.'):
      ext = '.' + ext

    cfg.source_files.append((name, data_length, ext))

  if not cfg.host or not cfg.library or not cfg.output_directory:
    raise ValueError(
      'Config must set connection.host, source.library, and destination.output_directory'
    )

  if not cfg.source_files:
    raise ValueError(
      'Config must have [source_files] with at least one source file and record length per line'
    )

  return cfg


def build_qsys_path(library: str, source_file: str, member: str | None, iasp_prefix: str) -> str:
  """Build IFS path: /QSYS.LIB/lib.LIB/file.FILE[/member.MBR]. Optional iasp_prefix at front."""

  lead: str = f'/{iasp_prefix}' if iasp_prefix else ''
  base = f'{lead}/QSYS.LIB/{library.upper()}.LIB/{source_file.upper()}.FILE'

  if member:
    return f'{base}/{member.upper()}.MBR'

  return base


def list_members(
  ftp: FTP,
  library: str,
  source_file: str,
  iasp_prefix: str,
  list_encoding: str = 'latin-1'
  ) -> list[str]:
  """List member names in library/source file. Returns list of member names (no .MBR).
  Listing is decoded with list_encoding (FTP sends dir listings in ASCII, not EBCDIC).
  """

  dir_path: str = build_qsys_path(library, source_file, None, iasp_prefix)
  raw: list[bytes] = []

  def collect(b: bytes) -> None:
    raw.append(b)

  try:
    ftp.retrbinary(f'NLST {dir_path}', collect)

  except Exception:
    raw.clear()

    try:
      ftp.retrbinary(f'LIST {dir_path}', collect)

    except Exception:
      raise

  # Directory listings are sent in ASCII by FTP; do not use EBCDIC (cp037) here
  data: str = b''.join(raw).decode(list_encoding, errors='replace')
  lines: list[str] = [ln.strip() for ln in data.splitlines()]
  names: list[str] = []

  for line in lines:
    if not line:
      continue

    # LIST format: parse last token ending with .MBR
    parts: list[str] = line.split()
    for part in reversed(parts):
      if part.upper().endswith('.MBR'):
        names.append(part[:-4].rstrip())
        break

    else:
      # NLST-style line: just the name or path
      names.append(line)

  result: list[str] = []
  for name in names:
    name: str = (name or '').strip()

    if not name:
      continue

    # NLST may return full path (e.g. /QSYS.LIB/LIB.LIB/F.FILE/MEMBER.MBR)
    if '/' in name:
      name: str = name.split('/')[-1]

    if name.upper().endswith('.MBR'):
      name: str = name[:-4].rstrip()

    # Only accept valid IBM i member names (1–10 chars, safe for RETR and filenames)
    if name and _VALID_MEMBER_RE.match(name):
      result.append(name)

  return result


def download_member(
  ftp: FTP,
  library: str,
  source_file: str,
  member: str,
  iasp_prefix: str,
  local_path: Path,
  encoding: str = 'cp037',
  record_length: int = 100,
) -> None:
  """Download one member; decode (e.g. EBCDIC) and write UTF-8, splitting by record_length."""

  remote: str = build_qsys_path(library, source_file, member, iasp_prefix)
  local_path.parent.mkdir(parents=True, exist_ok=True)
  chunks: list[bytes] = []

  def collect(b: bytes) -> None:
    chunks.append(b)

  ftp.retrbinary(f'RETR {remote}', collect)
  data: bytes = b''.join(chunks)
  text: str = data.decode(encoding, errors='replace')
  lines: list[str] = _source_to_lines(text, record_length)

  with open(local_path, 'w', encoding='utf-8', newline='\n') as f:
    f.write('\n'.join(lines))

    if lines:
      f.write('\n')


def run_sync(config_path: Path, username: str, password: str) -> None:
  """Load config, connect, and sync all source files into output_directory. Creates output and subdirs."""

  cfg = load_config(config_path)
  out_dir = Path(cfg.output_directory)

  if not out_dir.is_absolute():
    out_dir: Path = Path.cwd() / out_dir

  out_dir.mkdir(parents=True, exist_ok=True)

  ssh_key, ssh_key_warning = resolve_ssh_key_path(cfg.ssh_key_path)
  if ssh_key_warning:
    print(f'  {ssh_key_warning}', file=sys.stderr)

  if ssh_key is not None and not shutil.which('ssh'):
    print(
      '  SSH client not found on PATH; falling back to extension heuristics.',
      file=sys.stderr,
    )

    ssh_key = None

  ftp = FTP()

  try:
    ftp.connect(cfg.host, cfg.port)
    ftp.login(username, password)
    ftp.voidcmd('SITE NAMEFMT 1')
    ftp.voidcmd('TYPE I')

  except Exception as e:
    raise SystemExit(f'FTP connection failed: {e}') from e

  try:
    for source_file, record_length, default_ext in cfg.source_files:
      (out_dir / source_file).mkdir(parents=True, exist_ok=True)
      descriptor = default_ext if default_ext else extension_for_source_file(source_file)

      type_map: dict[str, str] = {}
      ssh_data_length: int | None = None

      if ssh_key is not None:
        type_map, ssh_data_length = fetch_member_types(
          cfg, username, source_file, ssh_key
        )

      # Prefer host AVGROWSIZE-12 when SSH metadata is available; else INI length.
      member_record_length = ssh_data_length if ssh_data_length is not None else record_length

      try:
        members = list_members(
          ftp, cfg.library, source_file, cfg.iasp_prefix, list_encoding='latin-1'
        )

      except Exception as e:
        print(f'  Skip {source_file}: list failed — {e}', file=sys.stderr)
        continue

      for member in members:
        if not member or len(member) > 10:
          continue

        typed_ext = extension_from_source_type(type_map.get(member.upper(), ''))
        ext: str = typed_ext if typed_ext else extension_for_member(descriptor, member)
        local_path = out_dir / source_file / f'{member}{ext}'

        try:
          download_member(
            ftp,
            cfg.library,
            source_file,
            member,
            cfg.iasp_prefix,
            local_path,
            cfg.encoding,
            member_record_length,
          )

          print(f'  {source_file}/{member}{ext}')

        except Exception as e:
          print(f'  FAIL {source_file}/{member}: {e}', file=sys.stderr)

  finally:
    try:
      ftp.quit()

    except Exception:
      ftp.close()


def main() -> None:
  ap = argparse.ArgumentParser(
    description='Sync iSeries source file members to a local directory via FTP.'
  )

  ap.add_argument(
    '--config',
    '-c',
    type=Path,
    required=True,
    help='Path to INI config file (host, library, output_directory, iasp_prefix, port).',
  )

  args = ap.parse_args()
  username: str = input('FTP user: ').strip()

  if not username:
    raise SystemExit('Username required.')

  password: str = getpass.getpass('FTP password: ')
  run_sync(args.config, username, password)


if __name__ == '__main__':
  main()
