# Contributing

Issues and pull requests are welcome. Costoscope is still early, so there is plenty of useful work that does not require a large change.

## Good first contributions

- **Add a missing model price.** Add an entry to `skills/costoscope/assets/prices.json`, following the existing entries. Include the official source URL and an as-of date.
- **Add a log format.** If a coding client you use has local usage logs that Costoscope does not read yet, add an adapter with a small fixture test. Do not include real prompts or private logs.
- **Fix a report or CLI issue.** A reproducible example and a focused fix help a lot. Include the output you saw and the output you expected.
- **Improve the docs or the synthetic demo** without changing behavior.

## Before opening a pull request

```shell
python3 -m unittest discover -s tests -p 'test_costoscope.py'
claude plugin validate --strict .
claude plugin validate --strict skills
```

- Keep each PR to one topic and describe what you tested.
- Use the Python standard library only.
- Never commit a real ledger, real session logs or a generated report containing private data.
- By contributing, you agree that your contribution is licensed under the repository's MIT license.

If you are unsure whether an idea fits, open an issue first and describe the use case.
