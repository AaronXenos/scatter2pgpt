# scatter2pgpt

[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-red.svg)](LICENSE)

A small helper to convert a MediaTek Android scatter XML file into a Primary GPT (`pgpt.bin`) image.

pgpt2scatter: [fayharinn/pgpt2scatter](https://github.com/fayharinn/pgpt2scatter).

## Usage

### Run via Python

```shell
python scatter2pgpt.py -s MT6897_Android_scatter.xml -b 0x1000 -c 0x3b96000000 -o pgpt_ufs.bin

python scatter2pgpt.py -s MT6897_Android_scatter.xml -b 512 -c 0x3b96000000 -t EMMC -o pgpt_emmc.bin
```

### Common options

- `-s, --scatter PATH` (required): path to the MediaTek scatter XML file.
- `-b, --block-size SIZE` (required): storage logical block size in bytes (e.g. `4096` / `0x1000` for UFS, `512` for eMMC).
- `-c, --capacity SIZE` (required): total capacity of `UFS_LU2` / `EMMC_USER` in bytes (decimal or `0x` hex, optional `B` suffix, e.g. `255919652864` or `0x3b96000000`). On a rooted Android device, you can get the hex size with:
  ```sh
  awk '{ printf "0x%x\n", $1 * 512 }' /sys/block/sdc/size
  ```
- `-o, --output PATH` (required): output path for the generated `pgpt.bin` file.
- `-t, --storage-type {UFS,EMMC}`: storage type in scatter XML; defaults to `UFS`.
- `-v, --version`: show version information and exit.

# Disclaimer

This project is an independent open-source tool and is not affiliated with, endorsed by, or associated with MediaTek Inc. in any way.

# License

Licensed under the [Apache License 2.0](LICENSE).

If you modify any files, you must include a prominent notice in each modified file stating that you changed it.
