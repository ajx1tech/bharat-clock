# Bharat Clock repository guidance

- Keep one AWS Lambda serving `index.html` and the JSON API through a Lambda Function URL. Use the single DynamoDB table `BharatClock` for rules and saved clocks. Keep existing API contracts compatible.
- Stay within the AWS Free plan. Keep reminder delivery optional and avoid dependencies that require the AWS Paid plan.
- Keep legal clocks and estimates deterministic. Source rules from the versioned `rules.json` seed, preserve source and verification metadata, and keep AI out of legal calculations.
- Keep the frontend in `index.html` using vanilla HTML, CSS, and JavaScript. Preserve the existing Content Security Policy and use `textContent` and the `el()` DOM helper for dynamic content. Keep `innerHTML`, external scripts, styles, and fonts out of the frontend.
- Maintain identical translation key sets across `en`, `hi`, and `mr`. Add translations in all three languages when adding a label or control.
- Use synthetic data in demos and tests. Keep AWS account IDs and real credentials out of repository files.
- Run `pytest -q` before shipping changes. Run `python scripts/build_lambda_zip.py` to test the full suite and package the Lambda.
