[M-E01 | initial launch criteria] Maintenance window is 12 days. Public search must return correct records in at least 95% of audited queries and p95 latency must be below 800 ms. Restricted records must never appear in public results.

[M-E02 | current index baseline] Current service returns correct records for 94/100 audited public queries. p95 latency is 1,100 ms. No restricted record appeared in the 100-query sample.

[M-E03 | candidate index estimate] Candidate index costs $8,000 to prepare. Vendor reports 96% relevance on its own 50-query benchmark and p95 latency 620 ms. Vendor benchmark excludes restricted records.

[M-E04 | migration plan] Export, transform, and reindex estimated at 5 days. Rollback takes 2 days. Estimate assumes one schema and no failed batches.
