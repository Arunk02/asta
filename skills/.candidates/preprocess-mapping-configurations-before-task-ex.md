---
name: preprocess-mapping-configurations-before-task-ex
description: when a cheaper tier fails to complete a task due to missing or invalid mappings that require higher-tier processing
tags: mapping, preprocessing, validation
confidence: 0.70
source: teacher
---

# Preprocess mapping configurations before task execution

## When to use
when a cheaper tier fails to complete a task due to missing or invalid mappings that require higher-tier processing

## Procedure
1. Verify all required mapping files exist and are up-to-date
2. Rebuild any necessary mappers (e.g., using MapStruct) to ensure consistency
3. Validate mappings against expected data structures before task execution

## Pitfalls
- Skipping rebuild steps results in inconsistent mappings and task failures

## Verification
- Cheaper tier completes task without escalation
- Mappings pass validation checks
