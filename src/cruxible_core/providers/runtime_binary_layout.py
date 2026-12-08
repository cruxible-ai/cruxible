"""Pure-stdlib Mach-O and ELF dynamic loader closure check for v4 shared runtimes.

Core deliberately avoids importing ``cruxible_provider_runtime`` at runtime so
verification of ``cruxible.provider.seal.v4`` environments works unconditionally
without depending on optional toolchain packages.
"""

from __future__ import annotations

import struct
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

_MAX_SYMLINK_DEPTH = 40

_MACHO_MAGIC_32_BE = 0xFEEDFACE
_MACHO_MAGIC_32_LE = 0xCEFAEDFE
_MACHO_MAGIC_64_BE = 0xFEEDFACF
_MACHO_MAGIC_64_LE = 0xCFFAEDFE
_MACHO_FAT_32_BE = 0xCAFEBABE
_MACHO_FAT_64_BE = 0xCAFEBABF
_MACHO_MAGICS = frozenset(
    {
        _MACHO_MAGIC_32_BE,
        _MACHO_MAGIC_32_LE,
        _MACHO_MAGIC_64_BE,
        _MACHO_MAGIC_64_LE,
        _MACHO_FAT_32_BE,
        _MACHO_FAT_64_BE,
    }
)
_MACHO_DYLIB_LOAD_CMDS = frozenset({0x0C, 0x20, 0x80000018, 0x8000001F, 0x80000023})
_MACHO_LC_RPATH = 0x8000001C
_MAX_MACHO_SLICES = 64
_MAX_MACHO_CMDS = 4096
_MAX_MACHO_CMDS_BYTES = 4 * 1024 * 1024

_ELF_PT_LOAD = 1
_ELF_PT_DYNAMIC = 2
_ELF_SHT_STRTAB = 3
_ELF_SHT_DYNAMIC = 6
_ELF_DT_NULL = 0
_ELF_DT_NEEDED = 1
_ELF_DT_STRTAB = 5
_ELF_DT_STRSZ = 10
_ELF_DT_RPATH = 15
_ELF_DT_RUNPATH = 29
_MAX_ELF_HEADERS = 4096
_MAX_ELF_DYNAMIC_BYTES = 4 * 1024 * 1024
_MAX_ELF_STRTAB_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True)
class _MachOSliceDeps:
    dylibs: tuple[str, ...]
    rpaths: tuple[str, ...]


@dataclass(frozen=True)
class _ElfDynamicDeps:
    needed: tuple[str, ...]
    rpath: tuple[str, ...]
    runpath: tuple[str, ...]
    has_runpath: bool


def _is_python_runtime_dep(name: str) -> bool:
    basename = name.rsplit("/", 1)[-1]
    return (
        basename.startswith("libpython")
        or basename in {"Python", "Python3"}
        or "Python.framework/" in name
        or "Python3.framework/" in name
    )


def _inventory_dirs(files: set[str], links: dict[str, str]) -> set[str]:
    dirs: set[str] = {""}
    for rel in (*files, *links):
        parts = rel.split("/")
        for depth in range(1, len(parts)):
            dirs.add("/".join(parts[:depth]))
    return dirs


def _normalize_rel_path(
    start_dir: str,
    rel_expr: str,
    *,
    existing_dirs: set[str] | None = None,
) -> str | None:
    stack = [part for part in start_dir.split("/") if part]
    for part in rel_expr.split("/"):
        if part in {"", "."}:
            continue
        if part == "..":
            if not stack:
                return None
            if existing_dirs is not None and "/".join(stack) not in existing_dirs:
                return None
            stack.pop()
        else:
            stack.append(part)
    return "/".join(stack)


def _resolve_in_inventory(
    start_dir: str,
    rel_expr: str,
    files: set[str],
    links: dict[str, str],
) -> str | None:
    dirs = _inventory_dirs(files, links)
    stack = [part for part in start_dir.split("/") if part]
    pending = list(rel_expr.split("/"))
    hops = 0
    seen_targets: set[tuple[str, tuple[str, ...]]] = set()
    while pending:
        part = pending.pop(0)
        if part in {"", "."}:
            continue
        if part == "..":
            if not stack:
                return None
            if "/".join(stack) not in dirs:
                return None
            stack.pop()
            continue
        stack.append(part)
        current = "/".join(stack)
        if current in links:
            state = (current, tuple(pending))
            if state in seen_targets or hops >= _MAX_SYMLINK_DEPTH:
                return None
            seen_targets.add(state)
            hops += 1
            stack.pop()
            pending = [*links[current].split("/"), *pending]
    final = "/".join(stack)
    return final if final in files else None


def _extract_cstr(buf: bytes, offset: int, limit: int) -> str:
    if offset < 0 or offset >= limit or limit > len(buf):
        raise ValueError("load command string offset out of bounds")
    end = buf.find(b"\x00", offset, limit)
    raw = buf[offset:limit] if end == -1 else buf[offset:end]
    if not raw:
        raise ValueError("empty dynamic library dependency string")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("non-UTF-8 dynamic library dependency string") from exc


def _parse_macho_slice(handle: BinaryIO, slice_offset: int, slice_size: int) -> _MachOSliceDeps:
    if slice_size < 28:
        raise ValueError("truncated Mach-O header")
    handle.seek(slice_offset)
    magic_bytes = handle.read(4)
    if len(magic_bytes) != 4:
        raise ValueError("truncated Mach-O magic")
    magic_be = struct.unpack(">I", magic_bytes)[0]
    if magic_be == _MACHO_MAGIC_64_BE:
        endian, header_size = ">", 32
    elif magic_be == _MACHO_MAGIC_64_LE:
        endian, header_size = "<", 32
    elif magic_be == _MACHO_MAGIC_32_BE:
        endian, header_size = ">", 28
    elif magic_be == _MACHO_MAGIC_32_LE:
        endian, header_size = "<", 28
    else:
        raise ValueError(f"unrecognized Mach-O magic {magic_be:#x}")
    if slice_size < header_size:
        raise ValueError("truncated Mach-O header")
    header_rest = handle.read(header_size - 4)
    if len(header_rest) != header_size - 4:
        raise ValueError("truncated Mach-O header")
    ncmds, sizeofcmds = struct.unpack_from(f"{endian}II", header_rest, 12)
    if (
        ncmds > _MAX_MACHO_CMDS
        or sizeofcmds > _MAX_MACHO_CMDS_BYTES
        or header_size + sizeofcmds > slice_size
    ):
        raise ValueError("Mach-O load commands exceed slice bounds")
    cmds = handle.read(sizeofcmds)
    if len(cmds) != sizeofcmds:
        raise ValueError("truncated Mach-O load commands")
    dylibs: list[str] = []
    rpaths: list[str] = []
    cursor = 0
    for _ in range(ncmds):
        if cursor + 8 > sizeofcmds:
            raise ValueError("truncated Mach-O load command header")
        cmd, cmdsize = struct.unpack_from(f"{endian}II", cmds, cursor)
        if cmdsize < 8 or cursor + cmdsize > sizeofcmds:
            raise ValueError("invalid Mach-O load command size")
        if cmd in _MACHO_DYLIB_LOAD_CMDS:
            if cmdsize < 24:
                raise ValueError("truncated Mach-O dylib load command")
            name_offset = struct.unpack_from(f"{endian}I", cmds, cursor + 8)[0]
            if name_offset < 24 or name_offset >= cmdsize:
                raise ValueError("invalid Mach-O dylib name offset")
            dylibs.append(_extract_cstr(cmds, cursor + name_offset, cursor + cmdsize))
        elif cmd == _MACHO_LC_RPATH:
            if cmdsize < 12:
                raise ValueError("truncated Mach-O LC_RPATH command")
            path_offset = struct.unpack_from(f"{endian}I", cmds, cursor + 8)[0]
            if path_offset < 12 or path_offset >= cmdsize:
                raise ValueError("invalid Mach-O LC_RPATH offset")
            rpaths.append(_extract_cstr(cmds, cursor + path_offset, cursor + cmdsize))
        cursor += cmdsize
    return _MachOSliceDeps(dylibs=tuple(dylibs), rpaths=tuple(rpaths))


def _parse_macho(handle: BinaryIO, file_size: int) -> tuple[_MachOSliceDeps, ...]:
    handle.seek(0)
    magic_be = struct.unpack(">I", handle.read(4))[0]
    if magic_be in {_MACHO_FAT_32_BE, _MACHO_FAT_64_BE}:
        if file_size < 8:
            raise ValueError("truncated universal Mach-O header")
        nfat = struct.unpack(">I", handle.read(4))[0]
        if nfat < 1 or nfat > _MAX_MACHO_SLICES:
            raise ValueError(f"invalid universal Mach-O slice count {nfat}")
        is_fat64 = magic_be == _MACHO_FAT_64_BE
        entry_fmt = ">IIQQII" if is_fat64 else ">IIIII"
        entry_size = struct.calcsize(entry_fmt)
        table_bytes = handle.read(nfat * entry_size)
        if len(table_bytes) != nfat * entry_size:
            raise ValueError("truncated universal Mach-O arch table")
        slices: list[_MachOSliceDeps] = []
        for idx in range(nfat):
            fields = struct.unpack_from(entry_fmt, table_bytes, idx * entry_size)
            offset, size = int(fields[2]), int(fields[3])
            if offset + size > file_size:
                raise ValueError("universal Mach-O slice exceeds file size")
            slices.append(_parse_macho_slice(handle, offset, size))
        return tuple(slices)
    return (_parse_macho_slice(handle, 0, file_size),)


def _read_elf_section_strtab(
    handle: BinaryIO,
    *,
    file_size: int,
    endian: str,
    is_64: bool,
    shoff: int,
    shentsize: int,
    shnum: int,
) -> tuple[tuple[int, int] | None, bytes | None]:
    if shoff == 0 or shnum == 0:
        return None, None
    min_sh_size = 64 if is_64 else 40
    if shnum > _MAX_ELF_HEADERS or shentsize < min_sh_size or shoff + shnum * shentsize > file_size:
        raise ValueError("invalid ELF section header table")
    handle.seek(shoff)
    sh_bytes = handle.read(shnum * shentsize)
    if len(sh_bytes) != shnum * shentsize:
        raise ValueError("truncated ELF section header table")
    sh_fmt = f"{endian}IIQQQQII" if is_64 else f"{endian}IIIIIIII"
    dyn_loc: tuple[int, int] | None = None
    dyn_link: int | None = None
    for idx in range(shnum):
        hdr = struct.unpack_from(sh_fmt, sh_bytes, idx * shentsize)
        sh_type, sh_offset, sh_size, sh_link = int(hdr[1]), int(hdr[4]), int(hdr[5]), int(hdr[6])
        if sh_type == _ELF_SHT_DYNAMIC:
            dyn_loc = (sh_offset, sh_size)
            dyn_link = sh_link
            break
    if dyn_link is None or dyn_link >= shnum:
        return dyn_loc, None
    str_hdr = struct.unpack_from(sh_fmt, sh_bytes, dyn_link * shentsize)
    str_type, str_off, str_sz = int(str_hdr[1]), int(str_hdr[4]), int(str_hdr[5])
    if (
        str_type != _ELF_SHT_STRTAB
        or str_sz > _MAX_ELF_STRTAB_BYTES
        or str_off + str_sz > file_size
    ):
        raise ValueError("invalid ELF dynamic string table section")
    handle.seek(str_off)
    return dyn_loc, handle.read(str_sz)


def _parse_elf(handle: BinaryIO, file_size: int) -> _ElfDynamicDeps:
    if file_size < 52:
        raise ValueError("truncated ELF header")
    handle.seek(0)
    ident = handle.read(16)
    ei_class, ei_data = ident[4], ident[5]
    if ei_class == 2:
        is_64, ehdr_size = True, 64
    elif ei_class == 1:
        is_64, ehdr_size = False, 52
    else:
        raise ValueError(f"unsupported ELF class {ei_class}")
    if ei_data == 1:
        endian = "<"
    elif ei_data == 2:
        endian = ">"
    else:
        raise ValueError(f"unsupported ELF endianness {ei_data}")
    if file_size < ehdr_size:
        raise ValueError("truncated ELF header")
    rest = handle.read(ehdr_size - 16)
    if is_64:
        (
            _type,
            _mach,
            _ver,
            _entry,
            phoff,
            shoff,
            _flags,
            _ehsz,
            phentsize,
            phnum,
            shentsize,
            shnum,
        ) = struct.unpack_from(f"{endian}HHIQQQIHHHHH", rest, 0)
    else:
        (
            _type,
            _mach,
            _ver,
            _entry,
            phoff,
            shoff,
            _flags,
            _ehsz,
            phentsize,
            phnum,
            shentsize,
            shnum,
        ) = struct.unpack_from(f"{endian}HHIIIIIHHHHH", rest, 0)

    load_segments: list[tuple[int, int, int]] = []
    dyn_loc: tuple[int, int] | None = None
    if phoff != 0 and phnum != 0:
        min_ph_size = 56 if is_64 else 32
        if (
            phnum > _MAX_ELF_HEADERS
            or phentsize < min_ph_size
            or phoff + phnum * phentsize > file_size
        ):
            raise ValueError("invalid ELF program header table")
        handle.seek(phoff)
        ph_bytes = handle.read(phnum * phentsize)
        for idx in range(phnum):
            base = idx * phentsize
            if is_64:
                p_type, _p_flags, p_offset, p_vaddr, _p_paddr, p_filesz = struct.unpack_from(
                    f"{endian}IIQQQQ", ph_bytes, base
                )
            else:
                p_type, p_offset, p_vaddr, _p_paddr, p_filesz = struct.unpack_from(
                    f"{endian}IIIII", ph_bytes, base
                )
            if p_type == _ELF_PT_LOAD:
                load_segments.append((int(p_vaddr), int(p_offset), int(p_filesz)))
            elif p_type == _ELF_PT_DYNAMIC:
                dyn_loc = (int(p_offset), int(p_filesz))

    sh_dyn_loc: tuple[int, int] | None = None
    sh_strtab: bytes | None = None
    if dyn_loc is None:
        sh_dyn_loc, sh_strtab = _read_elf_section_strtab(
            handle,
            file_size=file_size,
            endian=endian,
            is_64=is_64,
            shoff=int(shoff),
            shentsize=int(shentsize),
            shnum=int(shnum),
        )
        dyn_loc = sh_dyn_loc

    if dyn_loc is None:
        return _ElfDynamicDeps(needed=(), rpath=(), runpath=(), has_runpath=False)

    dyn_off, dyn_sz = dyn_loc
    if dyn_sz > _MAX_ELF_DYNAMIC_BYTES or dyn_off + dyn_sz > file_size:
        raise ValueError("invalid ELF dynamic table bounds")
    handle.seek(dyn_off)
    dyn_bytes = handle.read(dyn_sz)
    entry_fmt = f"{endian}qQ" if is_64 else f"{endian}iI"
    entry_sz = struct.calcsize(entry_fmt)

    needed_offsets: list[int] = []
    rpath_offsets: list[int] = []
    runpath_offsets: list[int] = []
    strtab_vaddr: int | None = None
    strtab_sz: int | None = None
    for off in range(0, len(dyn_bytes) - entry_sz + 1, entry_sz):
        d_tag, d_val = struct.unpack_from(entry_fmt, dyn_bytes, off)
        if d_tag == _ELF_DT_NULL:
            break
        if d_tag == _ELF_DT_NEEDED:
            needed_offsets.append(int(d_val))
        elif d_tag == _ELF_DT_RPATH:
            rpath_offsets.append(int(d_val))
        elif d_tag == _ELF_DT_RUNPATH:
            runpath_offsets.append(int(d_val))
        elif d_tag == _ELF_DT_STRTAB:
            strtab_vaddr = int(d_val)
        elif d_tag == _ELF_DT_STRSZ:
            strtab_sz = int(d_val)

    if not needed_offsets and not rpath_offsets and not runpath_offsets:
        return _ElfDynamicDeps(needed=(), rpath=(), runpath=(), has_runpath=False)

    strtab: bytes | None = None
    if strtab_vaddr is not None and strtab_sz is not None:
        if strtab_sz > _MAX_ELF_STRTAB_BYTES:
            raise ValueError("ELF dynamic string table too large")
        for p_vaddr, p_offset, p_filesz in load_segments:
            if p_vaddr <= strtab_vaddr and strtab_vaddr + strtab_sz <= p_vaddr + p_filesz:
                file_off = p_offset + (strtab_vaddr - p_vaddr)
                if file_off + strtab_sz <= file_size:
                    handle.seek(file_off)
                    strtab = handle.read(strtab_sz)
                    break
    if strtab is None:
        if sh_strtab is None:
            _, sh_strtab = _read_elf_section_strtab(
                handle,
                file_size=file_size,
                endian=endian,
                is_64=is_64,
                shoff=int(shoff),
                shentsize=int(shentsize),
                shnum=int(shnum),
            )
        strtab = sh_strtab
    if strtab is None:
        raise ValueError("could not locate ELF dynamic string table")

    def _elf_str(offset: int) -> str:
        if offset < 0 or offset >= len(strtab):
            raise ValueError("ELF string table offset out of bounds")
        end = strtab.find(b"\x00", offset)
        if end == -1:
            raise ValueError("unterminated ELF dynamic string")
        try:
            return strtab[offset:end].decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("non-UTF-8 ELF dynamic string") from exc

    needed = tuple(_elf_str(off) for off in needed_offsets)
    rpath_entries: list[str] = []
    for off in rpath_offsets:
        rpath_entries.extend(_elf_str(off).split(":"))
    runpath_entries: list[str] = []
    for off in runpath_offsets:
        runpath_entries.extend(_elf_str(off).split(":"))
    return _ElfDynamicDeps(
        needed=needed,
        rpath=tuple(rpath_entries),
        runpath=tuple(runpath_entries),
        has_runpath=bool(runpath_offsets),
    )


def _verify_macho_deps(
    slices: tuple[_MachOSliceDeps, ...],
    *,
    binary_rel: str,
    exe_dir: str,
    files: set[str],
    links: dict[str, str],
) -> None:
    loader_dir = binary_rel.rsplit("/", 1)[0] if "/" in binary_rel else ""
    dirs = _inventory_dirs(files, links)
    for slc in slices:
        for dep in slc.dylibs:
            if dep.rsplit("/", 1)[-1] == "libxcselect.dylib":
                raise ValueError(
                    f"unsupported shared runtime layout: {binary_rel} is an xcselect launcher shim"
                )
            is_py = _is_python_runtime_dep(dep)
            is_rel_token = dep.startswith(("@executable_path/", "@loader_path/", "@rpath/"))
            if not is_py and not is_rel_token:
                continue
            if dep.startswith("@executable_path/"):
                if (
                    _resolve_in_inventory(
                        exe_dir, dep.removeprefix("@executable_path/"), files, links
                    )
                    is None
                ):
                    raise ValueError(
                        f"unsupported shared runtime layout: {binary_rel} loads {dep!r} "
                        "outside the shared runtime"
                    )
            elif dep.startswith("@loader_path/"):
                if (
                    _resolve_in_inventory(
                        loader_dir, dep.removeprefix("@loader_path/"), files, links
                    )
                    is None
                ):
                    raise ValueError(
                        f"unsupported shared runtime layout: {binary_rel} loads {dep!r} "
                        "outside the shared runtime"
                    )
            elif dep.startswith("@rpath/"):
                suffix = dep.removeprefix("@rpath/")
                if not slc.rpaths:
                    raise ValueError(
                        f"unsupported shared runtime layout: {binary_rel} loads {dep!r} "
                        "without LC_RPATH"
                    )
                matched = False
                for rpath in slc.rpaths:
                    if rpath == "@executable_path":
                        base_dir, sub = exe_dir, ""
                    elif rpath.startswith("@executable_path/"):
                        base_dir, sub = exe_dir, rpath.removeprefix("@executable_path/")
                    elif rpath == "@loader_path":
                        base_dir, sub = loader_dir, ""
                    elif rpath.startswith("@loader_path/"):
                        base_dir, sub = loader_dir, rpath.removeprefix("@loader_path/")
                    else:
                        raise ValueError(
                            f"unsupported shared runtime layout: {binary_rel} searches "
                            f"external LC_RPATH {rpath!r} first"
                        )
                    if _normalize_rel_path(base_dir, sub, existing_dirs=dirs) is None:
                        raise ValueError(
                            f"unsupported shared runtime layout: {binary_rel} LC_RPATH "
                            f"{rpath!r} escapes the shared runtime"
                        )
                    candidate = f"{sub}/{suffix}" if sub else suffix
                    if _resolve_in_inventory(base_dir, candidate, files, links) is not None:
                        matched = True
                        break
                if not matched:
                    raise ValueError(
                        f"unsupported shared runtime layout: {binary_rel} loads {dep!r}, "
                        "unresolved via LC_RPATH inside the shared runtime"
                    )
            else:
                raise ValueError(
                    f"unsupported shared runtime layout: {binary_rel} loads Python runtime "
                    f"{dep!r} outside the shared runtime"
                )


def _verify_elf_deps(
    deps: _ElfDynamicDeps,
    *,
    binary_rel: str,
    files: set[str],
    links: dict[str, str],
) -> None:
    origin_dir = binary_rel.rsplit("/", 1)[0] if "/" in binary_rel else ""
    dirs = _inventory_dirs(files, links)
    search_paths = deps.runpath if deps.has_runpath else deps.rpath
    for needed in deps.needed:
        is_py = _is_python_runtime_dep(needed)
        has_origin = "$ORIGIN" in needed or "${ORIGIN}" in needed
        if not is_py and not has_origin:
            continue
        if "/" in needed:
            if needed.startswith("$ORIGIN/"):
                sub = needed.removeprefix("$ORIGIN/")
            elif needed.startswith("${ORIGIN}/"):
                sub = needed.removeprefix("${ORIGIN}/")
            else:
                raise ValueError(
                    f"unsupported shared runtime layout: {binary_rel} loads Python runtime "
                    f"{needed!r} outside the shared runtime"
                )
            if _resolve_in_inventory(origin_dir, sub, files, links) is None:
                raise ValueError(
                    f"unsupported shared runtime layout: {binary_rel} loads {needed!r} "
                    "outside the shared runtime"
                )
            continue
        if not search_paths:
            raise ValueError(
                f"unsupported shared runtime layout: {binary_rel} requires {needed!r} "
                "without DT_RUNPATH or DT_RPATH"
            )
        matched = False
        for entry in search_paths:
            if entry in {"$ORIGIN", "${ORIGIN}"}:
                sub = ""
            elif entry.startswith("$ORIGIN/"):
                sub = entry.removeprefix("$ORIGIN/")
            elif entry.startswith("${ORIGIN}/"):
                sub = entry.removeprefix("${ORIGIN}/")
            else:
                raise ValueError(
                    f"unsupported shared runtime layout: {binary_rel} searches non-$ORIGIN "
                    f"runpath {entry!r} before shared runtime"
                )
            if _normalize_rel_path(origin_dir, sub, existing_dirs=dirs) is None:
                raise ValueError(
                    f"unsupported shared runtime layout: {binary_rel} runpath {entry!r} "
                    "escapes the shared runtime"
                )
            candidate = f"{sub}/{needed}" if sub else needed
            if _resolve_in_inventory(origin_dir, candidate, files, links) is not None:
                matched = True
                break
        if not matched:
            raise ValueError(
                f"unsupported shared runtime layout: {binary_rel} requires {needed!r}, "
                "which does not resolve inside the shared runtime"
            )


def verify_shared_runtime_binary_layout(
    sources: Mapping[str, Path],
    *,
    interpreter: str,
    files: set[str],
    links: dict[str, str],
) -> None:
    """Confirm each Mach-O / ELF binary in a v4 runtime loads ``libpython`` inside the runtime."""

    exe_dir = interpreter.rsplit("/", 1)[0] if "/" in interpreter else ""
    for rel in sorted(files):
        binary_path = sources[rel]
        file_size = binary_path.stat().st_size
        with binary_path.open("rb") as handle:
            magic = handle.read(4)
            if len(magic) != 4:
                raise ValueError(
                    f"unsupported shared runtime layout: {rel} is shorter than 4 bytes"
                )
            if magic == b"\x7fELF":
                elf_deps = _parse_elf(handle, file_size)
                _verify_elf_deps(
                    elf_deps,
                    binary_rel=rel,
                    files=files,
                    links=links,
                )
            elif struct.unpack(">I", magic)[0] in _MACHO_MAGICS:
                slices = _parse_macho(handle, file_size)
                _verify_macho_deps(
                    slices,
                    binary_rel=rel,
                    exe_dir=exe_dir,
                    files=files,
                    links=links,
                )
            else:
                raise ValueError(
                    f"unsupported shared runtime layout: {rel} has unrecognized executable "
                    f"header {magic!r}"
                )
