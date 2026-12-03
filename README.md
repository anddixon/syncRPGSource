# Sync RPG Source

Sync iSeries/IBM i source file members to a local directory via FTP. The script downloads each member from the configured source files, decodes them (e.g. EBCDIC to UTF-8), and writes one file per member under the output directory. Useful for leveraging source analysis tools on a local PC.

## Prerequisites

- **Python 3** (uses the standard library only: `ftplib`, `subprocess`, etc.)
- FTP access to your iSeries/IBM i system
- Valid user credentials for the host
- Optional: OpenSSH `ssh` client on PATH and an SSH private key, if you want member extensions from IBM i `SOURCE_TYPE` (stock Qshell `db2` on the host)

## Running the Script

1. **Copy and edit the config file**

   Copy `sync.ini` to a file of your choice (e.g. `system.ini` or `myhost.ini`) and fill in the parameters (see [Configuration](#configuration) below).

2. **Run the script with your config**

   ```bash
   python syncRPGSource.py --config path/to/your.ini
   ```

   Or using the short option:

   ```bash
   python syncRPGSource.py -c path/to/your.ini
   ```

3. **Enter credentials when prompted**

   The script will prompt for:

   - **FTP user** — your iSeries/IBM i user profile name
   - **FTP password** — your password (input is hidden)

   Username and password are not stored in the INI file.

4. **Output**

   The script creates `output_directory` (from the INI) and one subdirectory per source file. Each member is saved as a file (e.g. `MEMBER.rpgle`) in the matching subdirectory. Progress is printed to the console; errors are written to stderr.

**Note:** If you have FTP authentication issues on Windows, running the script from WSL is recommended.

## Configuration

Configuration is read from an INI file specified with `--config` / `-c`. Use `sync.ini` as a template.

### `[connection]`

| Parameter       | Required | Description |
|-----------------|----------|-------------|
| `host`          | Yes      | iSeries/IBM i hostname or IP address (e.g. `your.iseries.host.example.com` or `192.168.1.10`). |
| `port`          | No       | FTP port. Default: `21`. |
| `ssh_key_path`  | No       | Path to an SSH private key for the **same** username you enter at the prompt. If present and non-empty, the script queries each source file’s members over SSH (stock Qshell `db2` / `QSYS2.SYSPARTITIONSTAT`) for `SOURCE_TYPE` (local extensions) and `AVGROWSIZE` (line wrap length = size − 12). Omit or leave blank to skip SSH and use INI/heuristics only. Do not quote the path. Key auth only; a missing/unreadable key soft-falls back with a warning. |
| `ssh_port`      | No       | SSH port. Default: `22`. |

### `[source]`

| Parameter     | Required | Description |
|---------------|----------|-------------|
| `library`     | Yes      | Library that contains the source files (e.g. `YOURLIB`). |
| `iasp_prefix` | No       | IASP path prefix if you are using an independent ASP (e.g. `SYSB`). Leave blank or omit for the system ASP. |
| `encoding`    | No       | Character encoding used for source member data on the host. Default: `cp037` (EBCDIC). Use this if your source is stored in a different encoding. |

### `[source_files]`

Lists each source file to sync. One line per source file.

**Format:** `source_file_name = full_record_length [, extension]`

- **source_file_name** — Name of the source physical file on the iSeries (e.g. `QRPGLESRC`, `QDDSSRC`).
- **full_record_length** — Full fixed record length of the source file (e.g. `112`, `132`). The script subtracts 12 for the IBM i source sequence/date fields before splitting source data.
- **extension** — Optional. Default/heuristic extension for saved members (e.g. `.rpgle`, `.dds`, `.clle`). If omitted, the script infers an extension from the source file name (e.g. QRPGLESRC → `.rpgle`). When SSH type lookup is enabled and a member has a non-blank `SOURCE_TYPE`, that type wins (e.g. `SQLRPGLE` → `.sqlrpgle`). Valid heuristic examples: `.rpgle`, `.sqlrpgle`, `.clle`, `.dds`, `.ddl`, `.txt`.

**Examples:**

```ini
QDDSSRC = 80, .dds
QCLLESRC = 112, .clle
QRPGLESRC = 132, .rpgle
MYSRC = 112
```

### `[destination]`

| Parameter          | Required | Description |
|--------------------|----------|-------------|
| `output_directory` | Yes      | Local directory where source will be synced. Can be relative (to the current working directory) or absolute. The script creates this directory and one subdirectory per source file (named after each source file). |

**Example:** If `output_directory = OUTPUT` and you have source files `QRPGLESRC` and `QDDSSRC`, the script creates `OUTPUT/QRPGLESRC/` and `OUTPUT/QDDSSRC/` and writes each member as a file (e.g. `OUTPUT/QRPGLESRC/MYPGM.rpgle`).

## Summary Checklist

- Set `[connection]` **host** (and **port** if not 21).
- Optionally set **ssh_key_path** (and **ssh_port** if not 22) for `SOURCE_TYPE`-based extensions.
- Set `[source]` **library**; set **iasp_prefix** only if using an IASP.
- Add at least one line in **`[source_files]`** with source file name, full record length, and optional extension.
- Set **`[destination]`** **output_directory** to the folder where you want the synced files.

Then run: `python syncRPGSource.py --config your.ini` and enter your FTP user and password when prompted.
