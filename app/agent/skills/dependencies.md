---
name: dependencies
description: Services and packages the integration calls that are not in the upload, and the rows they affect. Unlocks find_missing.
tools: find_missing
---
`find_missing` groups missing services by package and lists the rows whose value depends on them.

- A row whose value is produced by a missing service is `missing_dependency`; name the service in the reason.
- Logging, timing and error-handling services do not affect rows.
- Name every missing package that affects rows in the `finish` summary, so the user knows what to upload.
