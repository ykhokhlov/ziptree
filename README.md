# ziptree

What the script does:

- Accesses a test archive in our S3 bucket
- ​​`HEAD` → Finds out the ZIP size.
- ONE `Range GET` of the tail, for example, the last 128 KB:
- `bytes = size - 128KB .. size - 1`
- In these 128 KB:
- `rfind("PK\x05\x06")` → Found EOCD
- From EOCD, get `cd_offset`, `cd_size`
- ONE `Range GET` of the entire Central Directory:
- `bytes = cd_offset .. cd_offset + cd_size - 1`
- Parse the CD in memory → file tree.

Total:

- 2 S3 requests (tail + CD)
- Traffic: hundreds of kilobytes
- CPU: a little `struct.unpack`
- Memory: tens of megabytes maximum
