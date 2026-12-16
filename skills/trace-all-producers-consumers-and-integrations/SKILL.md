---
name: trace-all-producers-consumers-and-integrations
description: Trace every producer, consumer and integration of some behaviour, code, config, or other thing.
---

# Trace all producers, consumers and integrations

Use this skill to find and map every single producer, consumer and integration of some thing, e.g. some behaviour, code, config, etc.

## Principles

**Almost nothing lives in isolation.** Every behaviour, symbol, schema, file, or config is produced somewhere, consumed somewhere, and integrated into wider workflows. Stopping at the first call site or obvious reference misses indirect and downstream coupling.

**Trace every single link, upstream and downstream.** Find every single producer, consumer and integration of the thing of interest — direct and transitive — and spell out how each interacts with it, using the /find-root-cause skill so no hidden dependency or chain of interaction is missed.
