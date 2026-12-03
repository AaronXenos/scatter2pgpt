#!/usr/bin/env python3
"""Convert a MediaTek Android scatter XML file into a Primary GPT (pgpt.bin) image."""

import argparse
import math
import re
import struct
import sys
import uuid
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

VERSION_STRING = "v1.0.0"

# GPT format constants (UEFI Spec 2.10, Chapter 5: GUID Partition Table (GPT) Disk Layout)
# Spec: https://uefi.org/specs/UEFI/2.10/05_GUID_Partition_Table_Format.html
# Overview: https://en.wikipedia.org/wiki/GUID_Partition_Table
GPT_SIGNATURE = b"EFI PART"
GPT_REVISION = 0x00010000
GPT_HEADER_SIZE = 92
GPT_ENTRY_SIZE = 128
BASIC_DATA_TYPE_GUID = uuid.UUID("ebd0a0a2-b9e5-4433-87c0-68b6b72699c7")
DEFAULT_DISK_GUID = uuid.UUID(int=0)


@dataclass
class ScatterPartition:
    name: str
    linear_start_addr: int
    partition_size: int
    region: str
    operation_type: str
    is_reserved: bool


@dataclass
class GptPartition:
    name: str
    start_lba: int
    end_lba: int
    attributes: int = 0
    type_guid: uuid.UUID = BASIC_DATA_TYPE_GUID
    unique_guid: Optional[uuid.UUID] = None


def parse_size(value: str) -> int:
    """Parse a byte size string (decimal or 0x hex, optional 'B' suffix) into an integer.

    Args:
        value: Byte size string (e.g. "4096", "4096B", "0x1000", "0x3b96000000").

    Returns:
        Parsed size in bytes.

    Raises:
        argparse.ArgumentTypeError: If the format is invalid.
    """
    s = value.strip()
    if s.endswith(("B", "b")) and not s.lower().startswith("0x"):
        s = s[:-1].strip()
    elif re.fullmatch(r"0[xX][0-9a-fA-F]+\s+[bB]", s):
        s = s[:-1].strip()

    if re.fullmatch(r"0[xX][0-9a-fA-F]+", s):
        return int(s, 16)
    if re.fullmatch(r"\d+", s):
        return int(s, 10)
    raise argparse.ArgumentTypeError(f"Invalid byte size value: {value!r}")


def parse_partition_index_key(node: ET.Element, fallback_idx: int) -> Tuple[int, int]:
    """Build a sort key for <partition_index name="SYS<n>"> by integer suffix.

    Args:
        node: XML <partition_index> element.
        fallback_idx: Original document index used when name does not match SYS<n>.

    Returns:
        Tuple (priority, index): (0, n) for SYS<n>, otherwise (1, fallback_idx).
    """
    idx_name = (node.attrib.get("name") or "").strip()
    match = re.fullmatch(r"SYS(\d+)", idx_name, re.IGNORECASE)
    if match:
        return (0, int(match.group(1)))
    return (1, fallback_idx)


def select_storage_partitions(root: ET.Element, storage_type: str = "UFS") -> Tuple[str, str, List[ScatterPartition]]:
    """Select the specified storage type and its main user region, returning SYS-sorted partitions.

    Args:
        root: Parsed scatter XML root element.
        storage_type: Target storage type name in XML (e.g. "UFS" or "EMMC").

    Returns:
        Tuple of (storage_name, target_region, region_partitions).

    Raises:
        ValueError: If no matching <storage_type> element exists in the XML.
    """
    storage_nodes = root.findall("storage_type")
    if not storage_nodes:
        raise ValueError("No <storage_type> elements found in scatter XML.")

    target_storage = storage_type.strip().upper()
    selected_storage = None
    for node in storage_nodes:
        if node.attrib.get("name", "").strip().upper() == target_storage:
            selected_storage = node
            break
    if selected_storage is None:
        available = [node.attrib.get("name", "") for node in storage_nodes]
        raise ValueError(
            f"<storage_type name={target_storage!r}> not found in scatter XML (available: {available})."
        )

    storage_name = selected_storage.attrib.get("name", "UNKNOWN")
    partition_nodes = selected_storage.findall("partition_index")
    sorted_nodes = [
        node for _, node in sorted(
            enumerate(partition_nodes),
            key=lambda item: parse_partition_index_key(item[1], item[0]),
        )
    ]

    raw_partitions: List[ScatterPartition] = []
    for p in sorted_nodes:
        name = (p.findtext("partition_name") or "").strip()
        start_text = (p.findtext("linear_start_addr") or "0").strip()
        size_text = (p.findtext("partition_size") or "0").strip()
        region = (p.findtext("region") or "").strip()
        op_type = (p.findtext("operation_type") or "").strip().upper()
        is_reserved = (p.findtext("is_reserved") or "false").strip().lower() == "true"

        raw_partitions.append(
            ScatterPartition(
                name=name,
                linear_start_addr=int(start_text, 0),
                partition_size=int(size_text, 0),
                region=region,
                operation_type=op_type,
                is_reserved=is_reserved,
            )
        )

    # Determine the main user data region (e.g., UFS_LU2 or EMMC_USER).
    target_region = None
    for p in raw_partitions:
        if p.name.lower() == "pgpt":
            target_region = p.region
            break

    if target_region is None:
        preferred_regions = ("UFS_LU2", "EMMC_USER") if storage_name.upper() == "UFS" else ("EMMC_USER", "UFS_LU2")
        available_regions = {p.region for p in raw_partitions}
        for r in preferred_regions:
            if r in available_regions:
                target_region = r
                break

    if target_region is None:
        # Fallback: choose the region with the largest number of partitions.
        region_counts = {}
        for p in raw_partitions:
            region_counts[p.region] = region_counts.get(p.region, 0) + 1
        target_region = max(region_counts, key=region_counts.get)

    region_partitions = [p for p in raw_partitions if p.region == target_region]
    return storage_name, target_region, region_partitions


def build_gpt_layout(
        partitions: List[ScatterPartition],
        block_size: int,
        capacity: int,
) -> Tuple[List[GptPartition], int, int, int, int]:
    """Compute GPT partition LBA ranges and header geometry.

    Args:
        partitions: Raw ScatterPartition list for the selected user region.
        block_size: Logical block size in bytes (power of two >= 512).
        capacity: Total storage capacity in bytes (multiple of block_size).

    Returns:
        Tuple of (gpt_partitions, total_lbas, first_usable_lba, last_usable_lba, pgpt_size).

    Raises:
        ValueError: On invalid block_size, capacity, alignment, bounds, or overlapping partitions.
    """
    if block_size < 512 or (block_size & (block_size - 1)) != 0:
        raise ValueError(f"Block size must be a power of two >= 512, got {block_size}")
    if capacity < block_size * 4:
        raise ValueError(f"Capacity ({capacity} bytes) is too small for block size {block_size}")
    if capacity % block_size != 0:
        raise ValueError(f"Capacity ({capacity}) is not a multiple of block size ({block_size})")

    total_lbas = capacity // block_size

    pgpt_part = next((p for p in partitions if p.name.lower() == "pgpt"), None)
    sgpt_part = next((p for p in partitions if p.name.lower() == "sgpt"), None)

    gpt_source = [p for p in partitions if p.name.lower() not in ("pgpt", "sgpt")]
    if not gpt_source:
        raise ValueError("No GPT partitions found in the selected storage region.")

    min_pgpt_bytes = 2 * block_size + math.ceil((len(gpt_source) * GPT_ENTRY_SIZE) / block_size) * block_size
    if pgpt_part is not None:
        if pgpt_part.partition_size % block_size != 0:
            raise ValueError(
                f"pgpt partition size ({pgpt_part.partition_size:#x}) is not aligned to block size {block_size}")
        pgpt_size = pgpt_part.partition_size
        if pgpt_size < min_pgpt_bytes:
            raise ValueError(
                f"pgpt size ({pgpt_size} bytes) is smaller than required ({min_pgpt_bytes} bytes) "
                f"for {len(gpt_source)} partitions."
            )
    else:
        pgpt_size = max(min_pgpt_bytes, 0x8000)

    if sgpt_part is not None:
        if sgpt_part.partition_size % block_size != 0:
            raise ValueError(
                f"sgpt partition size ({sgpt_part.partition_size:#x}) is not aligned to block size {block_size}")
        sgpt_size = sgpt_part.partition_size
    else:
        sgpt_size = pgpt_size

    first_usable_lba = pgpt_size // block_size
    sgpt_lbas = sgpt_size // block_size
    last_usable_lba = total_lbas - 1 - sgpt_lbas

    if last_usable_lba < first_usable_lba:
        raise ValueError(
            f"Capacity ({capacity} bytes / {total_lbas} LBAs) is too small for pgpt + sgpt "
            f"(first_usable_lba={first_usable_lba}, last_usable_lba={last_usable_lba})."
        )

    # Identify reserved partitions placed at the end of the disk (before sgpt).
    reserved_indices = [
        idx for idx, p in enumerate(gpt_source)
        if p.is_reserved or p.operation_type == "RESERVED" or (0xFFFF0000 <= p.linear_start_addr <= 0xFFFFFFFF)
    ]
    reserved_set = set(reserved_indices)

    # Lay out reserved partitions backwards from last_usable_lba.
    reserved_ranges = {}
    cur_end = last_usable_lba
    for idx in reversed(reserved_indices):
        p = gpt_source[idx]
        if p.partition_size <= 0 or p.partition_size % block_size != 0:
            raise ValueError(
                f"Reserved partition {p.name!r} size ({p.partition_size:#x}) is not a positive multiple of block size {block_size}"
            )
        lba_count = p.partition_size // block_size
        start_lba = cur_end - lba_count + 1
        end_lba = cur_end
        reserved_ranges[idx] = (start_lba, end_lba)
        cur_end = start_lba - 1

    non_reserved_limit_lba = cur_end

    # Generate unique GUIDs using a single random UUIDv4 base + 0-based partition index in time_low,
    # matching MediaTek's pgpt convention.
    base_uuid_fields = list(uuid.uuid4().fields)

    gpt_partitions: List[GptPartition] = []
    for idx, p in enumerate(gpt_source):
        if idx in reserved_set:
            start_lba, end_lba = reserved_ranges[idx]
        else:
            if p.linear_start_addr % block_size != 0:
                raise ValueError(
                    f"Partition {p.name!r} start address ({p.linear_start_addr:#x}) is not aligned to block size {block_size}"
                )
            start_lba = p.linear_start_addr // block_size
            if p.operation_type == "NEEDRESIZE":
                end_lba = non_reserved_limit_lba
                if end_lba < start_lba:
                    raise ValueError(
                        f"Capacity too small for resizable partition {p.name!r}: "
                        f"start_lba={start_lba:#x}, available_end_lba={end_lba:#x}"
                    )
            else:
                if p.partition_size <= 0 or p.partition_size % block_size != 0:
                    raise ValueError(
                        f"Partition {p.name!r} size ({p.partition_size:#x}) is not a positive multiple of block size {block_size}"
                    )
                end_lba = start_lba + (p.partition_size // block_size) - 1

        if start_lba < first_usable_lba or end_lba > last_usable_lba or end_lba < start_lba:
            raise ValueError(
                f"Partition {p.name!r} LBA range [{start_lba:#x}, {end_lba:#x}] is outside usable range "
                f"[{first_usable_lba:#x}, {last_usable_lba:#x}]. Check --capacity."
            )

        part_uuid = uuid.UUID(fields=(idx, *base_uuid_fields[1:]))
        gpt_partitions.append(
            GptPartition(
                name=p.name,
                start_lba=start_lba,
                end_lba=end_lba,
                attributes=0,
                type_guid=BASIC_DATA_TYPE_GUID,
                unique_guid=part_uuid,
            )
        )

    # Check for overlaps between adjacent partitions.
    sorted_parts = sorted(gpt_partitions, key=lambda x: x.start_lba)
    for prev_p, next_p in zip(sorted_parts, sorted_parts[1:]):
        if prev_p.end_lba >= next_p.start_lba:
            raise ValueError(
                f"Overlapping partitions: {prev_p.name!r} [{prev_p.start_lba:#x}..{prev_p.end_lba:#x}] "
                f"and {next_p.name!r} [{next_p.start_lba:#x}..{next_p.end_lba:#x}]"
            )

    return gpt_partitions, total_lbas, first_usable_lba, last_usable_lba, pgpt_size


def build_protective_mbr(total_lbas: int, block_size: int) -> bytes:
    """Build LBA 0 Protective MBR padded to block_size.

    Ref: https://uefi.org/specs/UEFI/2.10/05_GUID_Partition_Table_Format.html#protective-mbr

    Args:
        total_lbas: Total device LBA count (capped at 0xFFFFFFFF in the MBR entry).
        block_size: Logical block size in bytes.

    Returns:
        Protective MBR bytes of length block_size.
    """
    mbr = bytearray(block_size)
    size_in_lba = min(total_lbas - 1, 0xFFFFFFFF)
    # Partition entry 0 at offset 446: boot=0, chs_start=0, type=0xEE, chs_end=0, start_lba=1, size
    struct.pack_into("<B3sB3sII", mbr, 446, 0x00, b"\x00\x00\x00", 0xEE, b"\x00\x00\x00", 1, size_in_lba)
    mbr[510:512] = b"\x55\xaa"
    return bytes(mbr)


def build_partition_entries(gpt_partitions: List[GptPartition]) -> bytes:
    """Serialize GPT partitions into a contiguous array of 128-byte entries.

    Ref: https://uefi.org/specs/UEFI/2.10/05_GUID_Partition_Table_Format.html#gpt-partition-entry-array

    Args:
        gpt_partitions: Resolved GptPartition list.

    Returns:
        Serialized partition entry array bytes.

    Raises:
        ValueError: If any partition name exceeds 36 UTF-16LE code units.
    """
    entries = bytearray(len(gpt_partitions) * GPT_ENTRY_SIZE)
    for idx, part in enumerate(gpt_partitions):
        encoded_name = part.name.encode("utf-16le")
        if len(encoded_name) > 72:
            raise ValueError(f"Partition name {part.name!r} exceeds 36 UTF-16 code units.")
        name_field = encoded_name.ljust(72, b"\x00")
        unique_guid = part.unique_guid or uuid.uuid4()
        struct.pack_into(
            "<16s16sQQQ72s",
            entries,
            idx * GPT_ENTRY_SIZE,
            part.type_guid.bytes_le,
            unique_guid.bytes_le,
            part.start_lba,
            part.end_lba,
            part.attributes,
            name_field,
        )
    return bytes(entries)


def build_gpt_header(
        total_lbas: int,
        first_usable_lba: int,
        last_usable_lba: int,
        num_entries: int,
        entries_crc32: int,
        block_size: int,
        disk_guid: uuid.UUID = DEFAULT_DISK_GUID,
) -> bytes:
    """Build LBA 1 Primary GPT Header with CRC32, padded to block_size.

    Ref: https://uefi.org/specs/UEFI/2.10/05_GUID_Partition_Table_Format.html#gpt-header

    Args:
        total_lbas: Total device LBA count (AlternateLBA = total_lbas - 1).
        first_usable_lba: First usable LBA.
        last_usable_lba: Last usable LBA.
        num_entries: Number of GPT partition entries.
        entries_crc32: CRC32 of the partition entry array.
        block_size: Logical block size in bytes.
        disk_guid: Disk GUID (defaults to all-zero GUID).

    Returns:
        Primary GPT header bytes of length block_size.
    """
    header_without_crc = struct.pack(
        "<8sIIIIQQQQ16sQIII",
        GPT_SIGNATURE,
        GPT_REVISION,
        GPT_HEADER_SIZE,
        0,  # HeaderCRC32 placeholder
        0,  # Reserved
        1,  # MyLBA
        total_lbas - 1,  # AlternateLBA
        first_usable_lba,
        last_usable_lba,
        disk_guid.bytes_le,
        2,  # PartitionEntryLBA
        num_entries,
        GPT_ENTRY_SIZE,
        entries_crc32,
    )
    header_crc32 = zlib.crc32(header_without_crc) & 0xFFFFFFFF

    header = bytearray(block_size)
    header[:GPT_HEADER_SIZE] = header_without_crc
    struct.pack_into("<I", header, 16, header_crc32)
    return bytes(header)


def generate_pgpt(
        scatter_path: Path,
        block_size: int,
        capacity: int,
        output_path: Path,
        storage_type: str = "UFS",
) -> None:
    """Parse a scatter XML file and write the generated Primary GPT image.

    Args:
        scatter_path: Input scatter XML file path.
        block_size: Logical block size in bytes.
        capacity: Total storage capacity in bytes.
        output_path: Output pgpt.bin file path.
        storage_type: Target storage type in scatter XML ("UFS" or "EMMC").
    """
    tree = ET.parse(scatter_path)
    root = tree.getroot()

    storage_name, region_name, region_partitions = select_storage_partitions(root, storage_type)
    gpt_partitions, total_lbas, first_usable_lba, last_usable_lba, pgpt_size = build_gpt_layout(
        region_partitions, block_size, capacity
    )

    mbr = build_protective_mbr(total_lbas, block_size)
    entries = build_partition_entries(gpt_partitions)
    entries_crc32 = zlib.crc32(entries) & 0xFFFFFFFF
    header = build_gpt_header(
        total_lbas=total_lbas,
        first_usable_lba=first_usable_lba,
        last_usable_lba=last_usable_lba,
        num_entries=len(gpt_partitions),
        entries_crc32=entries_crc32,
        block_size=block_size,
    )

    # Assemble Primary GPT layout: LBA 0 (Protective MBR) | LBA 1 (GPT Header) | LBA 2+ (Partition Entries)
    # Ref: https://uefi.org/specs/UEFI/2.10/05_GUID_Partition_Table_Format.html#guid-partition-table-gpt-disk-layout
    image = bytearray(pgpt_size)
    image[0:block_size] = mbr
    image[block_size: 2 * block_size] = header
    image[2 * block_size: 2 * block_size + len(entries)] = entries

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(image)

    print(f"Generated {output_path} ({len(image)} bytes)")
    print(f"  Storage: {storage_name} ({region_name})")
    print(f"  Block size: {block_size} bytes")
    print(f"  Capacity: {capacity} bytes ({total_lbas} LBAs)")
    print(f"  Usable LBAs: {first_usable_lba:#x} .. {last_usable_lba:#x}")
    print(f"  Partitions: {len(gpt_partitions)}")


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    """Parse CLI arguments (-s/--scatter, -b/--block-size, -c/--capacity, -o/--output, -t/--storage-type).

    Args:
        argv: Optional argument list; defaults to sys.argv[1:] when None.

    Returns:
        Parsed argparse.Namespace with scatter, block_size, capacity, output, and storage_type.
    """
    logo = f"""
╔═╗╔═╗╔═╗╔╦╗╔╦╗╔═╗╦═╗  ╔═╗  ╔═╗╔═╗╔═╗╔╦╗
╚═╗║  ╠═╣ ║  ║ ║╣ ╠╦╝  ╔═╝  ╠═╝║ ╦╠═╝ ║ 
╚═╝╚═╝╩ ╩ ╩  ╩ ╚═╝╩╚═  ╚═╝  ╩  ╚═╝╩   ╩  {VERSION_STRING}
Convert MediaTek Android scatter XML to Primary GPT (pgpt.bin)
by AaronXenos (https://github.com/AaronXenos)
"""
    print(logo[1:])

    example_text = """Examples:
  1. Generate UFS pgpt.bin (default storage type):
      scatter2pgpt.py -s MT6897_Android_scatter.xml -b 0x1000 -c 0x3b96000000 -o pgpt_ufs.bin

  2. Generate eMMC pgpt.bin:
      scatter2pgpt.py -s MT6897_Android_scatter.xml -b 512 -c 0x3b96000000 -t EMMC -o pgpt_emmc.bin
"""
    parser = argparse.ArgumentParser(
        description="Convert a MediaTek scatter XML file to a Primary GPT (pgpt.bin) image.",
        epilog=example_text,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "-s", "--scatter",
        required=True,
        type=Path,
        help="Path to the scatter XML file.",
    )
    parser.add_argument(
        "-b", "--block-size",
        required=True,
        type=parse_size,
        help="Storage logical block size in bytes (e.g. 4096 for UFS, 512 for eMMC).",
    )
    parser.add_argument(
        "-c", "--capacity",
        required=True,
        type=parse_size,
        help=(
            "Total capacity of UFS_LU2 / EMMC_USER in bytes "
            "(decimal or 0x hex, optional 'B' suffix, e.g. 255919652864 or 0x3b96000000). "
        ),
    )
    parser.add_argument(
        "-o", "--output",
        required=True,
        type=Path,
        help="Output path for the generated pgpt.bin file.",
    )
    parser.add_argument(
        "-t", "--storage-type",
        default="UFS",
        type=str.upper,
        choices=("UFS", "EMMC"),
        help="Storage type in scatter XML (UFS or EMMC, default: UFS).",
    )
    parser.add_argument(
        "-v", "--version",
        action="version",
        version=f"scatter2pgpt {VERSION_STRING}",
    )
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    """CLI entry point that parses arguments and runs pgpt generation.

    Args:
        argv: Optional argument list; defaults to sys.argv[1:] when None.

    Returns:
        Exit code (0 on success, 1 on error).
    """
    args = parse_args(argv)
    try:
        generate_pgpt(
            scatter_path=args.scatter,
            block_size=args.block_size,
            capacity=args.capacity,
            output_path=args.output,
            storage_type=args.storage_type,
        )
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
