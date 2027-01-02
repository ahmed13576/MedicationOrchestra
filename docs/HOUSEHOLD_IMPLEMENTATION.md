# Household implementation notes

These notes record the Pillow pin after the household work on `cursor/orchestra-household-impl-cc50`.

## Pillow pin

`backend/requirements.txt` pins `pillow==13.1.0`. PyPI published `13.1.0` on 2 January 2027. That is the patched release for `GHSA-rr9w-vmjp-9cg9` (`CVE-2026-137940`). GitHub's latest Pillow release tag is `13.1.0`. PyPI has no `13.0.1`.

This branch does not install Pillow from `main` and does not vendor an unreleased tree. CI runs `pip-audit --strict` with no advisory ignore.

## Advisory status

`GHSA-rr9w-vmjp-9cg9` affected Pillow `<= 13.0.0` (ImageMath integer divide and modulo of `INT32_MIN` by `-1`) and is patched in `13.1.0`. After the pin bump, `pip-audit -r backend/requirements.txt --strict --desc` is expected to exit 0.

`backend/services/image_service.py` imports `PIL.Image`. The backend does not call `PIL.ImageMath`.

## Recheck

```
curl -sS https://pypi.org/pypi/pillow/json
cd backend && pip-audit -r requirements.txt --strict --desc
```
