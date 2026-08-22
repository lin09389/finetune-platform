# Commands

This directory contains transport-free next-action routing helpers. Pi command
definitions, idempotency keys, transaction ordering, reconnect recovery, and
receipts are owned by `runtime/piWorkbenchController.ts`; UI code must not
recreate that protocol boundary.
