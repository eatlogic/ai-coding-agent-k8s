"""Reviewed metadata only: advisory descriptions are never executable inputs."""

import re

import httpx

from .errors import AdvisoryError

CVE_PATTERN = re.compile(r"CVE-\d{4}-\d{4,}", re.IGNORECASE)


class Advisor:
    def __init__(self, http: httpx.AsyncClient):
        self.http = http
        self.records: dict[str, dict] = {}

    async def lookup(self, cve: str) -> dict:
        cve = cve.upper()
        if not CVE_PATTERN.fullmatch(cve):
            raise AdvisoryError("Expected a CVE-YYYY-NNNN identifier")
        if cve in self.records:
            return self.records[cve]
        try:
            response = await self.http.get(
                "https://api.github.com/advisories",
                params={
                    "cve_id": cve,
                    "type": "reviewed",
                    "per_page": 100,
                },
            )
            response.raise_for_status()
            # Never silently choose from an incomplete result set.
            if response.links.get("next"):
                raise AdvisoryError("Too many advisory records; refusing ambiguous remediation")
            records = [
                r
                for r in response.json()
                if r["cve_id"] == cve and r["type"] == "reviewed" and not r["withdrawn_at"]
            ]
            if not records:
                record = await self._official(cve)
            elif len(records) != 1:
                raise AdvisoryError(
                    f"Multiple active reviewed advisories for {cve}; refusing to guess"
                )
            else:
                record = await self._reviewed(cve, records[0])
            self.records[cve] = record
            return record
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise AdvisoryError(
                f"Trusted advisory lookup failed ({type(exc).__name__}); publication blocked"
            ) from None

    async def _official(self, cve: str) -> dict:
        response = await self.http.get("https://cveawg.mitre.org/api/cve/" + cve)
        if response.status_code == 404:
            raise AdvisoryError(f"No public record or active reviewed advisory for {cve}")
        response.raise_for_status()
        record = response.json()
        meta = record["cveMetadata"]
        if meta["cveId"] != cve or meta["state"] != "PUBLISHED":
            raise AdvisoryError("Official record is not a matching published CVE")
        cna = record["containers"]["cna"]
        bulletins = [
            ref["url"]
            for ref in cna.get("references", [])
            if ref["url"].startswith("https://discuss.hashicorp.com/t/hcsec-")
        ]
        return {
            "cve": cve,
            "url": "https://www.cve.org/CVERecord?id=" + cve,
            "reviewed": False,
            "packages": [],
            "commits": [],
            "vendor_bulletins": bulletins,
            "reason": "Published CVE without reviewed fix metadata. Manual review required.",
        }

    async def _reviewed(self, cve: str, record: dict) -> dict:
        ghsa = record["ghsa_id"]
        if not re.fullmatch(r"GHSA-[a-z0-9]{4}-[a-z0-9]{4}-[a-z0-9]{4}", ghsa):
            raise AdvisoryError("Invalid advisory identifier")
        packages = [
            {
                "ecosystem": v["package"]["ecosystem"],
                "name": v["package"]["name"],
                "vulnerable_version_range": v["vulnerable_version_range"],
                "first_patched_version": v.get("first_patched_version"),
            }
            for v in record["vulnerabilities"]
        ]
        # Cross-check upstream Consul backport candidates, preserving the sample's strict scope.
        commits = []
        if any(
            p["ecosystem"] == "go"
            and (
                p["name"] == "github.com/hashicorp/consul"
                or p["name"].startswith("github.com/hashicorp/consul/")
            )
            for p in packages
        ):
            response = await self.http.get("https://api.osv.dev/v1/vulns/" + ghsa)
            response.raise_for_status()
            osv = response.json()
            if osv["id"] != ghsa or cve not in osv["aliases"] or osv.get("withdrawn"):
                raise AdvisoryError("Advisory sources disagree; refusing to backport")
            for ref in osv.get("references", []):
                match = re.fullmatch(
                    r"https://github\.com/hashicorp/consul/commit/([0-9a-f]{40}(?:[0-9a-f]{24})?)",
                    ref["url"],
                )
                if ref["type"] == "FIX" and match:
                    commits.append(match[1])
        return {
            "cve": cve,
            "ghsa": ghsa,
            "reviewed": True,
            "url": "https://github.com/advisories/" + ghsa,
            "packages": packages,
            "commits": sorted(set(commits)),
        }
