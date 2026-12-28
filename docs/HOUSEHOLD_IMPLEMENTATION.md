# Household implementation notes

These notes record the remaining dependency advisory after the household work on `cursor/orchestra-household-impl-cc50`.

## Pillow pin

`backend/requirements.txt` pins `pillow==13.0.0`. That is the newest release on PyPI as of 28 December 2026. PyPI has no `13.1.0` or later 13.x release. GitHub's latest Pillow release tag is `13.0.0`.

The pin stays at `13.0.0`. This branch does not install Pillow from `main`, does not vendor an unreleased tree, and does not add a `pip-audit` ignore.

## Remaining advisory

`pip-audit -r backend/requirements.txt --strict --desc` still exits 1 with one finding:

- package: `pillow` `13.0.0`
- advisory: `GHSA-rr9w-vmjp-9cg9` (`CVE-2026-137940`)
- issue: ImageMath integer divide and modulo of `INT32_MIN` by `-1`
- GitHub advisory: affected `<= 13.0.0`, patched `13.1.0`

The ImageMath fix is on Pillow `main` after the `13.0.0` release. Until PyPI publishes `13.1.0` or later, CI's `pip-audit --strict` step fails on this finding.

`backend/services/image_service.py` imports `PIL.Image`. The backend does not call `PIL.ImageMath`. The advisory still fails `--strict` because the installed package version is in the affected range.

## Recheck

```
curl -sS https://pypi.org/pypi/pillow/json
cd backend && pip-audit -r requirements.txt --strict --desc
```

When PyPI lists Pillow `>=13.1.0`, pin that release, then re-run `pip-audit --strict`, pytest, and `scripts/safety_invariant_audit.py`.
