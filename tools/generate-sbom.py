#!/usr/bin/env python3
"""Writes the Software Bill of Materials (SBOM) of the WiFi module firmware images in CycloneDX 1.7 JSON
with the fields BSI TR-03183-2 (version 2.1) requires.

Each image a target's build produced is a file component with its SHA-512 hash. An image is merged from
the bootloader, the partition table and the application, so the linker maps of the bootloader and the
application tell which inputs it contains: every object and archive member that contributes code or data.
The source and headers of a member built here come from the dependency records of the build, the Ninja
log of the CMake builds or the .d files of the ESP8266 make build, and the path of each of these files
decides the component it belongs to, see RULES. A file no rule covers fails the SBOM, as does a file
credited to Espressif whose header names another copyright holder or licence, and a field TR-03183-2
requires that a component lacks. cyclonedx-cli then checks the SBOM against the CycloneDX schema.

Usage: tools/generate-sbom.py [--esp-idf <dir>] [--esp8266-sdk <dir>] [--output <file>] [--list] [--no-validate]"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path

CYCLONEDX = '1.7'
PROJECT = Path(__file__).resolve().parent.parent
GITHUB = 'https://github.com/Duet3D/WiFiSocketServerRTOS'
RELEASE_ASSET = GITHUB + '/releases/download/v{version}/{filename}'
LICENCE = 'GPL-3.0-only'
MAP_NAME = 'WiFiSocketServerRTOS.map'
TOOLS = Path(os.environ.get('IDF_TOOLS_PATH', '~/.espressif')).expanduser().resolve() / 'tools'


@dataclass(frozen=True)
class Target:
    directory: str
    image: str
    chip: str
    sdk: str  # 'idf' or 'esp8266', the key of the SDK's rules


TARGETS = [
    Target('ESP8266', 'DuetWiFiServer.bin', 'ESP8266', 'esp8266'),
    Target('ESP32', 'DuetWiFiModule_32.bin', 'ESP32', 'idf'),
    Target('ESP32S3', 'DuetWiFiModule_32S3.bin', 'ESP32-S3', 'idf'),
    Target('ESP32C3', 'DuetWiFiModule_32C3.bin', 'ESP32-C3', 'idf'),
]

CREATORS: dict[str, dict[str, object]] = {
    'duet3d': {'name': 'Duet3D Ltd', 'url': ['https://www.duet3d.com']},
    'espressif': {'name': 'Espressif Systems (Shanghai) Co., Ltd.', 'url': ['https://www.espressif.com']},
    'cadence': {'name': 'Cadence Design Systems, Inc. (Tensilica)', 'url': ['https://www.cadence.com']},
    'berkeley': {'name': 'The Regents of the University of California', 'url': ['https://github.com/riscv/riscv-opcodes']},
    'intel': {'name': 'Intel Corporation (Zephyr project)', 'url': ['https://www.zephyrproject.org']},
    'joyent': {'name': 'Joyent, Inc. and other Node contributors', 'url': ['https://github.com/nodejs/http-parser']},
    'freertos': {'name': 'Amazon Web Services (FreeRTOS)', 'url': ['https://www.freertos.org']},
    'lwip': {'name': 'lwIP project', 'url': ['https://savannah.nongnu.org/projects/lwip/']},
    'mbedtls': {'name': 'Mbed TLS project (TrustedFirmware.org)', 'url': ['https://www.trustedfirmware.org/projects/mbed-tls/']},
    'hostap': {'name': 'Jouni Malinen and contributors (hostap)', 'url': ['https://w1.fi']},
    'spiffs': {'name': 'Peter Andersson', 'url': ['https://github.com/pellepl/spiffs']},
    'tlsf': {'name': 'Matthew Conte', 'url': ['https://github.com/mattconte/tlsf']},
    'linaro': {'name': 'Linaro Limited', 'url': ['https://www.linaro.org']},
    'arduino-esp8266': {'name': 'Hristo Gochkov (ESP8266 core for Arduino)', 'url': ['https://github.com/esp8266/Arduino']},
    'escher': {'name': 'Escher Technologies Limited', 'url': ['https://eschertech.com']},
    'newlib': {'name': 'newlib project (Red Hat, Inc. and contributors)', 'url': ['https://sourceware.org/newlib/']},
    'gnu': {'name': 'Free Software Foundation (GNU Compiler Collection)', 'url': ['https://gcc.gnu.org']},
}

# The texts of the licences neither SPDX nor ScanCode has an id for
LICENCE_TEXTS = {
    'LicenseRef-duet3d-Newlib': 'https://sourceware.org/git/?p=newlib-cygwin.git;a=blob;f=COPYING.NEWLIB',
    'LicenseRef-duet3d-eCv': GITHUB + '/blob/{commit}/src/ecv.h',
}


@dataclass(frozen=True)
class Kind:
    name: str
    creator: str
    licence: str
    description: str
    website: str | None = None
    cpe: str | None = None  # CPE 2.3 vendor:product, completed with the version
    sdk: bool = False  # whether this is the SDK itself, which is identified by the commit of its fork


KINDS = {
    'wssr': Kind('WiFiSocketServerRTOS', 'duet3d', LICENCE, 'The firmware\'s own code and its generated configuration', GITHUB),
    'esp-idf': Kind('esp-idf', 'espressif', 'Apache-2.0', 'Espressif IoT Development Framework, built from the Duet3D fork', 'https://github.com/espressif/esp-idf', 'espressif:esp-idf', True),
    'esp8266-rtos-sdk': Kind('ESP8266_RTOS_SDK', 'espressif', 'Apache-2.0', 'Espressif ESP8266 RTOS SDK, built from the Duet3D fork', 'https://github.com/espressif/ESP8266_RTOS_SDK', sdk=True),
    'esp-wifi-lib': Kind('esp32-wifi-lib', 'espressif', 'Apache-2.0', 'Closed-source Espressif Wi-Fi libraries, shipped prebuilt in the SDK', 'https://github.com/espressif/esp32-wifi-lib'),
    'esp-phy-lib': Kind('esp-phy-lib', 'espressif', 'Apache-2.0', 'Closed-source Espressif PHY and RF calibration libraries, shipped prebuilt in the SDK', 'https://github.com/espressif/esp-phy-lib'),
    'esp8266-wifi-lib': Kind('esp8266-wifi-lib', 'espressif', 'Apache-2.0', 'Closed-source Espressif Wi-Fi libraries, shipped prebuilt in the SDK', 'https://github.com/espressif/ESP8266_RTOS_SDK'),
    'esp8266-phy-lib': Kind('esp8266-phy-lib', 'espressif', 'Apache-2.0', 'Closed-source Espressif PHY and RF calibration libraries, shipped prebuilt in the SDK', 'https://github.com/espressif/ESP8266_RTOS_SDK'),
    'led-indicator': Kind('led_indicator', 'espressif', 'Apache-2.0', 'LED indicator component of ESP-IoT-Solution, vendored in components/indicator', 'https://github.com/espressif/esp-iot-solution'),
    'lwip': Kind('lwip', 'lwip', 'BSD-3-Clause', 'Lightweight TCP/IP stack, Espressif\'s fork vendored in the SDK', 'https://savannah.nongnu.org/projects/lwip/', 'lwip_project:lwip'),
    'mbedtls': Kind('mbedtls', 'mbedtls', 'Apache-2.0', 'Mbed TLS, vendored in the SDK', 'https://www.trustedfirmware.org/projects/mbed-tls/', 'arm:mbed_tls'),
    'freertos': Kind('FreeRTOS-Kernel', 'freertos', 'MIT', 'FreeRTOS kernel with Espressif\'s changes, vendored in the SDK', 'https://www.freertos.org', 'amazon:freertos'),
    'xtensa': Kind('xtensa', 'cadence', 'MIT', 'Xtensa configuration headers, RTOS port and the prebuilt hardware abstraction library, vendored in the SDK'),
    'riscv': Kind('riscv-headers', 'berkeley', 'BSD-3-Clause', 'RISC-V instruction and CSR encoding headers from riscv-opcodes and libfemto, vendored in the SDK', 'https://github.com/riscv/riscv-opcodes'),
    'intel-usb': Kind('zephyr-usb-headers', 'intel', 'Apache-2.0 AND BSD-3-Clause', 'USB device headers of the ESP32-S3 ROM from the Zephyr project, vendored in the SDK', 'https://www.zephyrproject.org'),
    'http-parser': Kind('http_parser', 'joyent', 'MIT', 'HTTP parser header from Node.js, vendored in the SDK', 'https://github.com/nodejs/http-parser'),
    'hostap': Kind('wpa_supplicant', 'hostap', 'BSD-3-Clause', 'WPA supplicant of hostap with Espressif\'s changes, vendored in the SDK', 'https://w1.fi/wpa_supplicant/'),
    'spiffs': Kind('spiffs', 'spiffs', 'MIT', 'SPI flash file system, vendored in the SDK', 'https://github.com/pellepl/spiffs'),
    'tlsf': Kind('tlsf', 'tlsf', 'BSD-3-Clause', 'Two-Level Segregated Fit memory allocator, vendored in the SDK', 'https://github.com/mattconte/tlsf'),
    'ubsan': Kind('ubsan', 'linaro', 'BSD-2-Clause', 'Undefined behaviour sanitizer handlers from HelenOS, vendored in the SDK', 'https://www.helenos.org'),
    'hspi': Kind('esp8266-arduino-spi', 'arduino-esp8266', 'LGPL-2.1-or-later', 'SPI library of the ESP8266 core for Arduino, adapted as HSPI in src/', 'https://github.com/esp8266/Arduino'),
    'ecv': Kind('ecv', 'escher', 'LicenseRef-duet3d-eCv', 'Escher C Verifier annotation header, src/ecv.h', 'https://eschertech.com'),
    'newlib': Kind('newlib', 'newlib', 'LicenseRef-duet3d-Newlib', 'newlib C library of the toolchain', 'https://sourceware.org/newlib/'),
    'gcc': Kind('gcc-runtime', 'gnu', 'GPL-3.0-or-later WITH GCC-exception-3.1', 'libgcc, libstdc++ and the C runtime start files of the toolchain', 'https://gcc.gnu.org', 'gnu:gcc'),
}

# The component of each file by its path in the build directory, the project, the SDK or a toolchain.
# The first rule whose pattern matches the start of the path wins
RULES: dict[str, list[tuple[str, str]]] = {
    'build': [
        (r'', 'wssr'),
    ],
    'project': [
        (r'components/indicator/', 'led-indicator'),
        (r'(src|main)/', 'wssr'),
    ],
    'idf': [
        (r'components/esp_wifi/lib/', 'esp-wifi-lib'),
        (r'components/esp_phy/lib/', 'esp-phy-lib'),
        (r'components/xtensa/[^/]+/libxt_hal\.a$', 'xtensa'),
        (r'components/lwip/lwip/', 'lwip'),
        (r'components/mbedtls/mbedtls/', 'mbedtls'),
        (r'components/wpa_supplicant/src/', 'hostap'),
        (r'components/spiffs/spiffs/', 'spiffs'),
        (r'components/', 'esp-idf'),
    ],
    'esp8266': [
        (r'components/esp8266/lib/libgcc\.a$', 'gcc'),
        (r'components/esp8266/lib/libhal\.a$', 'xtensa'),
        (r'components/esp8266/lib/lib(phy|rtc)\.a$', 'esp8266-phy-lib'),
        (r'components/esp8266/lib/', 'esp8266-wifi-lib'),
        (r'components/lwip/lwip/', 'lwip'),
        (r'components/mbedtls/mbedtls/', 'mbedtls'),
        (r'components/wpa_supplicant/src/', 'hostap'),
        (r'components/spiffs/spiffs/', 'spiffs'),
        (r'components/freertos/freertos/', 'freertos'),
        (r'components/', 'esp8266-rtos-sdk'),
    ],
    'toolchain': [
        (r'[^/]+/lib/gcc/', 'gcc'),
        (r'[^/]+/[^/]+/include/c\+\+/', 'gcc'),
        (r'[^/]+/[^/]+/lib/(.+/)?lib(stdc\+\+|supc\+\+)\.a$', 'gcc'),
        (r'[^/]+/[^/]+/lib/(.+/)?(lib(c|c_nano|g|g_nano|m|nosys)\.a|crt0\.o)$', 'newlib'),
        (r'[^/]+/[^/]+/(sys-)?include/', 'newlib'),
    ],
}

# The SDKs and src/ mix their own files with code of others in the same directories, so the copyright
# notices of a file credited to one of these components decide: the first notice of somebody else assigns
# it to that holder's component, and a holder not listed in HOLDERS fails the SBOM
OWN_HOLDERS = {'esp-idf': 'espressif', 'esp8266-rtos-sdk': 'espressif', 'led-indicator': 'espressif', 'wssr': 'duet3d'}
HOLDERS = [
    (r'hristo gochkov', 'hspi'),
    (r'escher technologies', 'ecv'),
    (r'tensilica|cadence', 'xtensa'),
    (r'amazon', 'freertos'),
    (r'swedish institute|minix 3', 'lwip'),
    (r'arm limited|mbed tls contributors', 'mbedtls'),
    (r'jouni malinen', 'hostap'),
    (r'matthew conte', 'tlsf'),
    (r'linaro', 'ubsan'),
    (r'regents of the university of california|libfemto', 'riscv'),
    (r'intel corporation', 'intel-usb'),
    (r'joyent', 'http-parser'),
]


class SbomError(Exception):
    pass


def git(repository: Path, *args: str) -> str:
    return subprocess.run(['git', '-C', str(repository), *args], check=True, capture_output=True, text=True).stdout.strip()


def github_url(repository: Path) -> str:
    url = git(repository, 'remote', 'get-url', 'origin')
    url = re.sub(r'^(ssh://)?git@github\.com[:/]', 'https://github.com/', url)
    return url.removesuffix('.git')


def sha512(path: Path) -> str:
    return hashlib.sha512(path.read_bytes()).hexdigest()


def enclosed(expression: str) -> bool:
    """Whether the parenthesis an SPDX expression starts with closes at its end"""
    if not expression.startswith('('):
        return False
    depth = 0
    for i, char in enumerate(expression):
        if char == '(':
            depth += 1
        elif char == ')':
            depth -= 1
            if depth == 0:
                return i == len(expression) - 1
    return False


def and_terms(expression: str) -> list[str]:
    """The top-level AND terms of an SPDX expression"""
    expression = expression.strip()
    if enclosed(expression):
        return and_terms(expression[1:-1])
    terms: list[str] = []
    depth = start = 0
    for i, char in enumerate(expression):
        if char == '(':
            depth += 1
        elif char == ')':
            depth -= 1
        elif depth == 0 and expression.startswith(' AND ', i):
            terms.append(expression[start:i].strip())
            start = i + 5
    return terms + [expression[start:].strip()]


def all_of(expressions: set[str]) -> str:
    terms = {t for e in expressions for t in and_terms(e)}
    return ' AND '.join(f'({t})' if ' ' in t and not enclosed(t) else t for t in sorted(terms))


def licenses(expression: str) -> list[dict[str, object]]:
    """A component's licences as TR-03183-2 maps them to CycloneDX: its distribution licence is the
    concluded one and its original licence, which its creator assigned, the declared one. No licence
    was analysed beyond what the creators declare, so the two are the same."""
    def entry(acknowledgement: str) -> dict[str, object]:
        if re.fullmatch(r'[\w.+-]+', expression) and not expression.startswith('LicenseRef-'):
            return {'license': {'id': expression, 'acknowledgement': acknowledgement}}
        return {'expression': expression, 'acknowledgement': acknowledgement}
    return [entry('concluded'), entry('declared')]


def licence_references(expression: str, commit: str) -> list[dict[str, str]]:
    return [{'type': 'license', 'url': LICENCE_TEXTS[ref].format(commit=commit), 'comment': ref}
            for ref in sorted(set(re.findall(r'LicenseRef-[\w.-]+', expression)))]


def properties(pairs: list[tuple[str, str]]) -> list[dict[str, str]]:
    return [{'name': name, 'value': value} for name, value in pairs]


# The linked inputs


# A section of an input in the memory map: its name, unless that is too long and on the line before,
# its address, its size and the input
SECTION = re.compile(r'^\s*(?:\S+\s+)?0x[0-9a-f]+\s+0x([0-9a-f]+)\s+(\S+?\.(?:a\([^)]+\)|o|obj))\s*$', re.MULTILINE)


def linked_inputs(map_file: Path) -> set[tuple[Path, str | None]]:
    """The archive members and objects that contribute code or data to an image, from its linker map"""
    text = map_file.read_text(errors='replace')
    start = text.find('Linker script and memory map')
    if start < 0:
        raise SbomError(f'{map_file} has no memory map')
    inputs: set[tuple[Path, str | None]] = set()
    for match in SECTION.finditer(text, start):
        if int(match.group(1), 16):
            archive, _, member = match.group(2).partition('(')
            inputs.add((Path(os.path.normpath(map_file.parent / archive)), member[:-1] or None))
    return inputs


def ninja_deps(build: Path) -> dict[str, list[str]]:
    """The source and headers of each output, from the binary Ninja dependency log (format version 4):
    path records hold a path and its checksum, dependency records the ids of an output, of its mtime
    (two words) and of its inputs. A later record of an output replaces an earlier one."""
    data = (build / '.ninja_deps').read_bytes()
    if not data.startswith(b'# ninjadeps\n') or int.from_bytes(data[12:16], 'little') != 4:
        raise SbomError(f'{build}/.ninja_deps is not a Ninja dependency log of version 4')
    paths: list[str] = []
    deps: dict[str, list[str]] = {}
    position = 16
    while position + 4 <= len(data):
        header = int.from_bytes(data[position:position + 4], 'little')
        size = header & 0x7FFFFFFF
        record = data[position + 4:position + 4 + size]
        position += 4 + size
        if header & 0x80000000:
            ids = [int.from_bytes(record[i:i + 4], 'little') for i in range(0, size, 4)]
            deps[paths[ids[0]]] = [paths[i] for i in ids[3:]]
        else:
            paths.append(record[:-4].rstrip(b'\0').decode())
    return deps


def make_deps(depfile: Path) -> list[str]:
    """The source and headers of an object, from the first rule of the .d file the compiler wrote"""
    rule = depfile.read_text().replace('\\\n', ' ').split('\n', 1)[0]
    return rule.split(':', 1)[1].split()


@dataclass
class Build:
    """The dependency records of the application or bootloader build of a target"""
    directory: Path
    ninja: dict[str, list[str]] | None = None
    objects: dict[Path, dict[str, list[Path]]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if (self.directory / '.ninja_deps').is_file():
            self.ninja = ninja_deps(self.directory)

    def sources(self, archive: Path, member: str) -> list[Path]:
        """The source and headers of an archive member built here"""
        if self.ninja is not None:
            pattern = re.compile(rf'{re.escape(str(archive.parent.relative_to(self.directory)))}/CMakeFiles/[^/]+\.dir/(.+/)?{re.escape(member)}')
            found = [path for output, paths in self.ninja.items() if pattern.fullmatch(output) for path in paths]
        else:
            if archive.parent not in self.objects:
                index: dict[str, list[Path]] = {}
                for directory, _, files in os.walk(archive.parent):
                    for name in files:
                        index.setdefault(name, []).append(Path(directory) / name)
                self.objects[archive.parent] = index
            found = [path for obj in self.objects[archive.parent].get(member, []) if obj.with_suffix('.d').is_file()
                     for path in make_deps(obj.with_suffix('.d'))]
        if not found:
            raise SbomError(f'{archive}({member}) has no dependency record in {self.directory}')
        return [Path(os.path.normpath(self.directory / path)) for path in found]


# The components


@dataclass(frozen=True)
class Root:
    kind: str  # the key of the rules for files in it
    directory: Path


def root_of(path: Path, target: Target, build: Path, sdk: Path) -> Root | None:
    for root in (Root('build', build), Root('project', PROJECT), Root(target.sdk, sdk)):
        if path.is_relative_to(root.directory):
            return root
    if path.is_relative_to(TOOLS) and len(path.relative_to(TOOLS).parts) > 2:
        return Root('toolchain', TOOLS.joinpath(*path.relative_to(TOOLS).parts[:2]))
    return None


def component_of(path: Path, root: Root) -> str | None:
    relative = path.relative_to(root.directory).as_posix()
    return next((key for pattern, key in RULES[root.kind] if re.match(pattern, relative)), None)


# A copyright notice at the start of a comment line, not one a sentence cites
NOTICE = re.compile(r'^[\s/*#;!-]*(?:SPDX-FileCopyrightText:|Copyright\b)\s*(.*)', re.IGNORECASE | re.MULTILINE)
SPDX_LICENCE = re.compile(r'SPDX-License-Identifier:\s*([^\n*]+)')


def checked_file(path: Path, key: str) -> tuple[str, str | None]:
    """The component of a file its path credits to a component of OWN_HOLDERS, and the reason it fails if
    it carries a notice of an unknown holder or an SPDX licence its component does not have"""
    if path.suffix in ('.a', '.o', '.obj'):
        return key, None
    head = path.read_bytes()[:4096].decode(errors='replace')
    own = OWN_HOLDERS[key]
    for notice in (n.strip() for n in NOTICE.findall(head)):
        if not notice or own in notice.lower() or re.match(r'(notice|holders?\b|and\b|[\W]*$)', notice, re.IGNORECASE):
            continue
        key = next((k for pattern, k in HOLDERS if re.search(pattern, notice, re.IGNORECASE)), '')
        if not key:
            return key, f'copyright {notice}'
        break
    terms = and_terms(KINDS[key].licence)
    if wrong := [licence.strip() for licence in SPDX_LICENCE.findall(head) if licence.strip() not in terms]:
        return key, f'licence {wrong[0]} in {KINDS[key].name}'
    return key, None


def header_value(directory: Path, filename: str, pattern: str) -> str | None:
    for header in sorted(directory.rglob(filename)):
        if match := re.search(pattern, header.read_text(errors='replace')):
            return match.group(1)
    return None


def last_changed(repository: Path, files: set[Path]) -> str:
    """The date of the last commit of a component's files, the version TR-03183-2 asks for when a
    component has none"""
    date = git(repository, 'log', '-1', '--format=%cI', '--', *sorted(str(f.relative_to(repository)) for f in files))
    if not date:
        raise SbomError(f'none of the files of a component in {repository} is committed: {", ".join(sorted(map(str, files))[:3])}')
    return date


def version_of(key: str, root: Root, files: set[Path], project_version: str) -> str:
    directory = root.directory
    if key == 'wssr':
        return project_version
    if KINDS[key].sdk:
        return git(directory, 'describe', '--tags', '--dirty')
    version = None
    if key == 'lwip':
        parts = [header_value(directory / 'components/lwip', 'init.h', rf'#define\s+LWIP_VERSION_{part}\s+(\d+)') for part in ('MAJOR', 'MINOR', 'REVISION')]
        version = '.'.join(parts) if all(parts) else None  # type: ignore[arg-type]
    elif key == 'mbedtls':
        version = header_value(directory / 'components/mbedtls', 'version.h', r'#define\s+MBEDTLS_VERSION_STRING\s+"([^"]+)"')
    elif key == 'freertos':
        version = header_value(directory / 'components/freertos', 'task.h', r'#define\s+tskKERNEL_VERSION_NUMBER\s+"V?([^"]+)"')
    elif key == 'newlib':
        version = header_value(directory, '_newlib_version.h', r'#define\s+_NEWLIB_VERSION\s+"([^"]+)"')
    elif key == 'gcc' and root.kind == 'toolchain':
        version = next((d.name for d in sorted(directory.glob('*/lib/gcc/*/*')) if re.fullmatch(r'\d[\d.]*', d.name)), None)
    elif key == 'gcc':
        version = next((m.group(1).decode() for f in files if (m := re.search(rb'GCC: \([^)]*\) (\d[\d.]*)', f.read_bytes()))), None)
    elif key in ('esp-wifi-lib', 'esp-phy-lib', 'spiffs') and root.kind == 'idf':
        submodule = {'esp-wifi-lib': 'components/esp_wifi/lib', 'esp-phy-lib': 'components/esp_phy/lib', 'spiffs': 'components/spiffs/spiffs'}[key]
        version = git(directory / submodule, 'rev-parse', 'HEAD')
    elif root.kind != 'toolchain':
        version = last_changed(directory, files)
    if not version:
        raise SbomError(f'cannot tell the version of {KINDS[key].name} in {directory}')
    return version


def library_component(key: str, root: Root, version: str, project_commit: str) -> dict[str, object]:
    kind = KINDS[key]
    component: dict[str, object] = {
        'bom-ref': f'{kind.name}@{version}',
        'type': 'framework' if kind.sdk else 'library',
        'name': kind.name,
        'version': version,
        'description': kind.description,
        'manufacturer': CREATORS[kind.creator],
        'licenses': licenses(kind.licence),
    }
    references = [{'type': 'website', 'url': kind.website}] if kind.website else []
    if root.kind in ('idf', 'esp8266'):
        commit = git(root.directory, 'rev-parse', 'HEAD')
        url = github_url(root.directory)
        references.append({'type': 'source-distribution', 'url': f'{url}/tree/{commit}', 'comment': f'commit {commit} of the SDK fork'})
        if kind.sdk:
            component['purl'] = f'pkg:github/{url.removeprefix("https://github.com/").lower()}@{commit}'
            tag = re.sub(r'^v|-\d+-g[0-9a-f]+(-dirty)?$', '', version)
            if kind.cpe:
                component['cpe'] = f'cpe:2.3:a:{kind.cpe}:{tag}:*:*:*:*:*:*:*'
    elif root.kind in ('project', 'build'):
        references.append({'type': 'source-distribution', 'url': f'{GITHUB}/tree/{project_commit}', 'comment': f'commit {project_commit}'})
    if kind.cpe and not kind.sdk and re.fullmatch(r'\d[\w.]*', version):
        component['cpe'] = f'cpe:2.3:a:{kind.cpe}:{version}:*:*:*:*:*:*:*'
    component['externalReferences'] = references + licence_references(kind.licence, project_commit)
    component['properties'] = properties([('duet3d:sbom:kind', 'library')])
    return component


# The SBOM


def bsi_properties(filename: str) -> list[tuple[str, str]]:
    """The properties TR-03183-2 requires of every file. An image is executable firmware that keeps no
    record of the components it was made from"""
    return [('bsi:component:filename', filename),
            ('bsi:component:executable', 'executable'),
            ('bsi:component:archive', 'no archive'),
            ('bsi:component:structured', 'unstructured')]


def build_sbom(idf: Path, esp8266: Path, listing: bool) -> dict[str, object]:
    project_version = header_value(PROJECT / 'src', 'Config.h', r'#define\s+VERSION_MAIN\s+"([^"]+)"')
    if not project_version:
        raise SbomError('src/Config.h has no VERSION_MAIN')
    commit = git(PROJECT, 'rev-parse', 'HEAD')
    if git(PROJECT, 'status', '--porcelain', '--untracked-files=no'):
        print(f'warning: the working tree has uncommitted changes, the SBOM names commit {commit}', file=sys.stderr)

    # A component has the same version in every image, the version of all its files in one SDK or toolchain
    contents: dict[tuple[Root, str], set[Path]] = {}
    built: list[tuple[Target, Path, set[tuple[Root, str]], set[str]]] = []
    unknown: set[str] = set()
    foreign: set[str] = set()
    for target in TARGETS:
        build = PROJECT / target.directory
        image = build / target.image
        maps = [build / MAP_NAME, build / 'bootloader' / 'bootloader.map']
        if not image.is_file():
            print(f'  SKIP    {target.directory} (not built)', file=sys.stderr)
            continue
        if missing := [str(m) for m in maps if not m.is_file()]:
            raise SbomError(f'{target.image} has no linker map {", ".join(missing)}')
        sdk = idf if target.sdk == 'idf' else esp8266
        if not (sdk / '.git').exists():
            raise SbomError(f'{sdk} is not a git checkout, cannot tell the SDK version')

        linked: set[tuple[Root, str]] = set()
        toolchains: set[str] = set()
        for map_file in maps:
            records = Build(map_file.parent)
            for archive, member in sorted(linked_inputs(map_file), key=str):
                compiled = member is not None and archive.is_relative_to(map_file.parent)
                for path in records.sources(archive, member) if compiled else [archive]:  # type: ignore[arg-type]
                    root = root_of(path, target, build, sdk)
                    key = component_of(path, root) if root else None
                    if root is None or key is None:
                        unknown.add(f'{path} ({archive.name}({member}) of {target.image})' if compiled else str(path))
                        continue
                    if root.kind == 'toolchain':
                        toolchains.add(root.directory.relative_to(TOOLS).as_posix())
                    if key in OWN_HOLDERS:
                        key, failure = checked_file(path, key)
                        if failure:
                            foreign.add(f'{path}: {failure}')
                            continue
                    contents.setdefault((root, key), set()).add(path)
                    linked.add((root, key))
                    if listing:
                        print(f'{target.directory}\t{key}\t{path}')
        built.append((target, image, linked, toolchains))

    if unknown:
        raise SbomError('no rule in RULES assigns these linked files to a component:\n  ' + '\n  '.join(sorted(unknown)))
    if foreign:
        raise SbomError('these files carry a copyright notice of an unknown holder or a licence their component does not have, see HOLDERS:\n  ' + '\n  '.join(sorted(foreign)))
    if not built:
        raise SbomError('no firmware images found, build the targets first')

    components: dict[str, dict[str, object]] = {}
    refs_of: dict[tuple[Root, str], str] = {}
    for (root, key), paths in contents.items():
        component = library_component(key, root, version_of(key, root, paths, project_version), commit)
        components.setdefault(str(component['bom-ref']), component)
        refs_of[root, key] = str(component['bom-ref'])

    images: list[dict[str, object]] = []
    dependencies: dict[str, list[str]] = {}
    for target, image, linked, toolchains in built:
        refs = sorted({refs_of[pair] for pair in linked})
        digest = sha512(image)
        ref = f'{target.image}@{project_version}'
        images.append({
            'bom-ref': ref,
            'type': 'firmware',
            'name': target.image,
            'version': project_version,
            'description': f'WiFi module firmware for the {target.chip}: bootloader, partition table and application, as M997 S1 flashes it',
            'manufacturer': CREATORS['duet3d'],
            'hashes': [{'alg': 'SHA-512', 'content': digest}],
            'licenses': licenses(all_of({str(components[r]['licenses'][0].get('expression') or components[r]['licenses'][0]['license']['id']) for r in refs})),  # type: ignore[index, union-attr]
            'externalReferences': [{'type': 'distribution', 'url': RELEASE_ASSET.format(version=project_version, filename=target.image),
                                    'hashes': [{'alg': 'SHA-512', 'content': digest}]}],
            'properties': properties(bsi_properties(target.image) + [('duet3d:sbom:kind', 'file'), ('duet3d:chip', target.chip)]
                                     + [('duet3d:toolchain', t) for t in sorted(toolchains)]),
        })
        dependencies[ref] = refs

    purl = f'pkg:github/duet3d/wifisocketserverrtos@{commit}'
    product: dict[str, object] = {
        'bom-ref': purl,
        'type': 'firmware',
        'name': 'WiFiSocketServerRTOS',
        'version': project_version,
        'description': 'Firmware for the Espressif Wi-Fi modules on Duet boards',
        'manufacturer': CREATORS['duet3d'],
        'licenses': licenses(LICENCE),
        'purl': purl,
        'externalReferences': [{'type': 'vcs', 'url': f'{GITHUB}.git'}, {'type': 'website', 'url': GITHUB},
                               {'type': 'source-distribution', 'url': f'{GITHUB}/tree/{commit}', 'comment': f'commit {commit}'}],
        'properties': properties([('duet3d:sbom:kind', 'product')]),
    }
    graph = [{'ref': purl, 'dependsOn': [str(i['bom-ref']) for i in images]}]
    graph += [{'ref': ref, 'dependsOn': refs} for ref, refs in dependencies.items()]
    graph += [{'ref': ref, 'dependsOn': []} for ref in sorted(components)]
    timestamp = datetime.datetime.fromtimestamp(int(os.environ.get('SOURCE_DATE_EPOCH', datetime.datetime.now().timestamp())), datetime.timezone.utc)
    bom: dict[str, object] = {
        '$schema': f'http://cyclonedx.org/schema/bom-{CYCLONEDX}.schema.json',
        'bomFormat': 'CycloneDX',
        'specVersion': CYCLONEDX,
        'version': 1,
        'metadata': {
            'timestamp': timestamp.strftime('%Y-%m-%dT%H:%M:%SZ'),
            'manufacturer': CREATORS['duet3d'],
            # The generator may be newer than the commit it describes, so its git blob hash identifies it
            'tools': {'components': [{'type': 'application', 'name': 'generate-sbom.py', 'version': git(PROJECT, 'hash-object', __file__),
                                      'manufacturer': CREATORS['duet3d'], 'externalReferences': [{'type': 'vcs', 'url': f'{GITHUB}.git'}]}]},
            'component': product,
        },
        'components': images + sorted(components.values(), key=lambda c: (str(c['name']).lower(), str(c['version']))),
        'dependencies': graph,
        # Every image lists all it contains, and what is compiled into an image has no dependencies of its own
        'compositions': [{'aggregate': 'complete', 'dependencies': [g['ref'] for g in graph]}],
    }
    # The same build gives the same serial number, as it does the same SBOM
    content = json.dumps(bom, sort_keys=True).encode()
    return {'$schema': bom.pop('$schema'), 'bomFormat': bom.pop('bomFormat'), 'specVersion': bom.pop('specVersion'),
            'serialNumber': f'urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, hashlib.sha256(content).hexdigest())}'} | bom


# The checks


BSI_VALUES = {'bsi:component:executable': {'executable', 'non-executable'},
              'bsi:component:archive': {'archive', 'no archive'},
              'bsi:component:structured': {'structured', 'unstructured'}}


def tr03183_check(bom: dict[str, object]) -> list[str]:
    """Errors for the fields BSI TR-03183-2 (version 2.1) requires, which the CycloneDX schema leaves
    optional. The images are fully described; the product and the libraries compiled into the images
    are logical components, which need no filename, hash or file properties."""
    errors: list[str] = []
    metadata: dict[str, object] = bom['metadata']  # type: ignore[assignment]
    components: list[dict[str, object]] = [metadata['component']] + bom['components']  # type: ignore[operator]

    def has_contact(entity: object) -> bool:
        e: dict[str, object] = entity or {}  # type: ignore[assignment]
        return bool(e.get('url')) or any(c.get('email') for c in e.get('contact', []))  # type: ignore[union-attr, attr-defined]

    if not metadata.get('timestamp'):
        errors.append('the SBOM has no timestamp')
    if not has_contact(metadata.get('manufacturer')):
        errors.append('the SBOM has no creator with a URL or email address (metadata.manufacturer)')
    dependencies = {d['ref'] for d in bom['dependencies']}  # type: ignore[index, union-attr]
    stated = {ref for c in bom['compositions'] for ref in c['dependencies']  # type: ignore[union-attr, index]
              if c['aggregate'] in ('complete', 'incomplete', 'unknown')}  # type: ignore[index]
    for c in components:
        props = {p['name']: p['value'] for p in c.get('properties', [])}  # type: ignore[union-attr, index]
        kind = props.get('duet3d:sbom:kind')
        missing = [f for f in ('name', 'version', 'licenses') if not c.get(f)]
        if not has_contact(c.get('manufacturer')):
            missing.append('creator with a URL or email address (manufacturer)')
        if kind == 'file':
            if not props.get('bsi:component:filename'):
                missing.append('bsi:component:filename')
            missing += [f'{name} ({" or ".join(sorted(allowed))})' for name, allowed in BSI_VALUES.items() if props.get(name) not in allowed]
            hashes = [h for r in c.get('externalReferences', []) if r['type'] == 'distribution' for h in r.get('hashes', [])]  # type: ignore[union-attr, index]
            if not any(h['alg'] == 'SHA-512' for h in hashes):
                missing.append('SHA-512 hash on a distribution reference')
        if kind is None:
            missing.append('duet3d:sbom:kind')
        if c['bom-ref'] not in dependencies:
            missing.append('entry in dependencies')
        if c['bom-ref'] not in stated:
            missing.append('composition saying whether its dependencies are complete')
        if missing:
            errors.append(f'{c["bom-ref"]} has no ' + ', '.join(missing))
    return errors


def validate(path: Path) -> None:
    """Checks an SBOM against the CycloneDX schema with cyclonedx-cli"""
    if shutil.which('cyclonedx') is None:
        raise SbomError('cyclonedx (cyclonedx-cli) is not installed: install it or pass --no-validate')
    result = subprocess.run(['cyclonedx', 'validate', '--input-file', str(path), '--input-format', 'json',
                             '--input-version', f'v{CYCLONEDX.replace(".", "_")}', '--fail-on-errors'], capture_output=True, text=True)
    if result.returncode != 0:
        raise SbomError(f'{path.name} is not valid CycloneDX {CYCLONEDX}:\n' + (result.stdout + result.stderr).strip())


def main() -> int:
    parser = argparse.ArgumentParser(description='Writes the BSI TR-03183-2 SBOM of the built firmware images')
    parser.add_argument('--esp-idf', type=Path, default=Path(os.environ.get('ESP_IDF', PROJECT.parent / 'esp-idf')), help='the ESP-IDF checkout')
    parser.add_argument('--esp8266-sdk', type=Path, default=Path(os.environ.get('ESP8266_SDK', PROJECT.parent / 'ESP8266_RTOS_SDK')), help='the ESP8266 RTOS SDK checkout')
    parser.add_argument('--output', type=Path, help='the output file, by default WiFiSocketServerRTOS-<version>-sbom.json in the project root')
    parser.add_argument('--list', action='store_true', help='print each linked file and its component')
    parser.add_argument('--no-validate', action='store_true', help='skip the CycloneDX schema check')
    args = parser.parse_args()
    try:
        bom = build_sbom(args.esp_idf.resolve(), args.esp8266_sdk.resolve(), args.list)
        if errors := tr03183_check(bom):
            raise SbomError('the SBOM lacks fields BSI TR-03183-2 requires:\n  ' + '\n  '.join(errors))
        output = args.output or PROJECT / f'WiFiSocketServerRTOS-{bom["metadata"]["component"]["version"]}-sbom.json'  # type: ignore[index]
        output.write_text(json.dumps(bom, indent=2) + '\n')
        if not args.no_validate:
            validate(output)
        images = sum(1 for c in bom['components'] if c['type'] == 'firmware')  # type: ignore[union-attr, index]
        print(f'  SBOM    {output} ({images} images, {len(bom["components"]) - images} components)')  # type: ignore[arg-type]
    except (SbomError, subprocess.CalledProcessError) as e:
        print(f'error: {e}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
