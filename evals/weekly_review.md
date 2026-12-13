# Local Qwen evaluation, December 11, 2026

Five reference questions were fixed before inference. Each ran once, without conversation history or cache, through the dashboard's retrieval, analyst, streaming synthesis and validation graph. The model was local Qwen2.5-7B-Instruct-AWQ, with a 768-token output cap per call. The as-of timestamp and expected source IDs are in weekly_reference.json. The archive is mutable; weekly_results_baseline.json preserves the retrieved IDs and actual outputs for this run.

| Case | Manual assessment | Evidence |
|---|---|---|
| Annual core CPI forecast | Fail | Retrieved the record containing the 2.9% forecast. Figure validation rejected the draft. |
| Monthly core CPI surprise | Partial | Recognized the missing actual but incorrectly said the calendar lacked forecast details. The monthly forecast was 0.2%. |
| Fed employment statement | Partial | Correctly described employment and unemployment with the official citation. Added an unsupported characterization of the projections; the retrieved release only announces attached tables. |
| JPY leveraged funds | Fail | Retrieved both weeks. A model call exceeded the context window before delivering the comparison. |
| RBNZ rate from the USD view | Fail | Retrieved the official 3.0% update. Figure validation rejected the draft. |

Full credit requires answering the question correctly, citing the expected evidence and adding no unsupported factual claims. Partial credit denotes a correct core observation with a material omission or unsupported addition. No validated answer is a failure. Retrieval and citation coverage are calculated independently; neither is a semantic correctness score. The dashboard may display source records as a fallback.

This is a diagnostic baseline, not a representative accuracy estimate. It does not measure alert precision, recall, caching or conversational memory.


## After the repair

The same five questions and source IDs were rerun against local Qwen. All five final answers matched the reference and cited the required records. The calendar lookup reported both the monthly forecast and absence of an actual; the JPY comparison cited both weeks; the FOMC answer limited itself to the statement. The final run is in weekly_results.json.

Four questions used deterministic synthesis from retrieved fields. The FOMC question used model synthesis. These cases informed the fixes, so this measures regression recovery, not performance on held-out questions.
