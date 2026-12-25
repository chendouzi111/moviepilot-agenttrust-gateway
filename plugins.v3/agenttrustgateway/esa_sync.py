"""阿里云 ESA 自动配置：DDNS 记录、回源规则和安全同步。"""
import base64
import hashlib
import hmac
import json
import time
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone


class AliyunESAError(Exception):
    pass


class AliyunESA:
    ENDPOINT = "https://esa.cn-hangzhou.aliyuncs.com/"
    ALIDNS_ENDPOINT = "https://alidns.aliyuncs.com/"

    def __init__(self, access_key_id: str, access_key_secret: str):
        if not access_key_id or not access_key_secret:
            raise AliyunESAError("阿里云 AccessKey 未配置")
        self.ak = access_key_id
        self.sk = access_key_secret

    @staticmethod
    def _pe(value) -> str:
        return urllib.parse.quote(str(value), safe="~")

    def rpc(self, action: str, params: dict = None, version: str = "2024-09-10", method: str = "POST") -> dict:
        p = {
            "Format": "JSON",
            "Version": version,
            "AccessKeyId": self.ak,
            "SignatureMethod": "HMAC-SHA1",
            "Timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "SignatureVersion": "1.0",
            "SignatureNonce": str(uuid.uuid4()),
            "Action": action,
        }
        for k, v in (params or {}).items():
            if v is not None:
                if isinstance(v, bool):
                    v = "true" if v else "false"
                p[k] = v
        canon = "&".join("%s=%s" % (self._pe(k), self._pe(p[k])) for k in sorted(p))
        string_to_sign = "GET" if method == "GET" else "POST"
        sts = string_to_sign + "&%2F&" + self._pe(canon)
        sig = base64.b64encode(hmac.new((self.sk + "&").encode(), sts.encode(), hashlib.sha1).digest()).decode()
        p["Signature"] = sig
        data = urllib.parse.urlencode(p).encode()
        req = urllib.request.Request(self.ENDPOINT + "?" + data.decode(), method="GET") if method == "GET" else urllib.request.Request(
            self.ENDPOINT, data=data, method="POST", headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
        )
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                body = resp.read().decode("utf-8", errors="replace")
        except Exception as error:
            raise AliyunESAError(f"ESA API 请求失败：{error}")
        try:
            result = json.loads(body)
        except Exception:
            raise AliyunESAError("ESA API 返回非 JSON")
        if isinstance(result, dict) and result.get("Code") and not result.get("RequestId"):
            raise AliyunESAError(str(result.get("Message") or result.get("Code")))
        return result

    def alidns_rpc(self, action: str, params: dict = None, version: str = "2015-01-09", method: str = "GET") -> dict:
        """调用阿里云 DNS（云解析）API；ESA 采用 CNAME 接入时需要自动维护 CNAME。"""
        p = {
            "Format": "JSON",
            "Version": version,
            "AccessKeyId": self.ak,
            "SignatureMethod": "HMAC-SHA1",
            "Timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "SignatureVersion": "1.0",
            "SignatureNonce": str(uuid.uuid4()),
            "Action": action,
        }
        for k, v in (params or {}).items():
            if v is not None:
                if isinstance(v, bool):
                    v = "true" if v else "false"
                p[k] = v
        canon = "&".join("%s=%s" % (self._pe(k), self._pe(p[k])) for k in sorted(p))
        string_to_sign = "GET" if method == "GET" else "POST"
        sts = string_to_sign + "&%2F&" + self._pe(canon)
        sig = base64.b64encode(hmac.new((self.sk + "&").encode(), sts.encode(), hashlib.sha1).digest()).decode()
        p["Signature"] = sig
        data = urllib.parse.urlencode(p).encode()
        req = urllib.request.Request(self.ALIDNS_ENDPOINT + "?" + data.decode(), method="GET") if method == "GET" else urllib.request.Request(
            self.ALIDNS_ENDPOINT, data=data, method="POST", headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
        )
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                body = resp.read().decode("utf-8", errors="replace")
        except Exception as error:
            raise AliyunESAError(f"阿里云 DNS API 请求失败：{error}")
        try:
            result = json.loads(body)
        except Exception:
            raise AliyunESAError("阿里云 DNS API 返回非 JSON")
        if isinstance(result, dict) and result.get("Code"):
            raise AliyunESAError(str(result.get("Message") or result.get("Code")))
        return result

    def ensure_dns_cname(self, site: dict, fqdn: str) -> str:
        """ESA 站点为 CNAME 接入时，在阿里云 DNS 中确保 fqdn CNAME 到 ESA 边缘域名。"""
        access = str(site.get("AccessType") or "").strip().upper()
        zone = str(site.get("CnameZone") or "").strip().strip(".")
        site_name = str(site.get("SiteName") or "").strip().strip(".")
        fqdn = str(fqdn or "").strip().lower().strip(".")
        if access != "CNAME" or not zone or not site_name or not fqdn:
            return "skipped"
        if fqdn != site_name and not fqdn.endswith("." + site_name):
            return "skipped"
        rr = fqdn[: -len(site_name)].rstrip(".") if fqdn != site_name else "@"
        target = f"{fqdn}.{zone}"
        result = self.alidns_rpc(
            "DescribeDomainRecords",
            {"DomainName": site_name, "RRKeyWord": rr, "PageSize": 100},
            method="GET",
        )
        records = (result.get("DomainRecords") or {}).get("Record") or []
        same = [r for r in records if str(r.get("RR") or "").lower() == rr.lower()]
        cname = next((r for r in same if str(r.get("Type") or "").upper() == "CNAME"), None)
        if cname:
            current = str(cname.get("Value") or "").strip().strip(".").lower()
            if current == target.lower():
                return "unchanged"
            self.alidns_rpc(
                "UpdateDomainRecord",
                {
                    "RecordId": str(cname.get("RecordId") or ""),
                    "RR": rr,
                    "Type": "CNAME",
                    "Value": target,
                    "TTL": 600,
                    "Line": "default",
                },
                method="GET",
            )
            return "updated"
        if same:
            types = ",".join(sorted({str(r.get("Type") or "") for r in same}))
            raise AliyunESAError(f"阿里云 DNS 中 {rr} 已存在非 CNAME 记录（{types}），请先手动处理后重试")
        self.alidns_rpc(
            "AddDomainRecord",
            {
                "DomainName": site_name,
                "RR": rr,
                "Type": "CNAME",
                "Value": target,
                "TTL": 600,
                "Line": "default",
            },
            method="GET",
        )
        return "created"

    def find_site(self, domain: str) -> dict:
        sites = self.rpc("ListSites", {"PageNumber": 1, "PageSize": 100}, method="GET").get("Sites", [])
        labels = domain.strip(".").split(".")
        candidates = [".".join(labels[i:]) for i in range(len(labels) - 1)]
        by_name = {str(s.get("SiteName", "")).lower(): s for s in sites}
        for cand in sorted(candidates, key=len, reverse=True):
            if cand.lower() in by_name:
                return by_name[cand.lower()]
        raise AliyunESAError(f"阿里云 ESA 中未找到域名 {domain} 对应的站点，请先在 ESA 接入根域名")

    def ensure_record(self, site_id: str, name: str, ipv6: str) -> str:
        records = self.rpc("ListRecords", {"SiteId": site_id}, method="GET").get("Records", [])
        target = None
        for r in records:
            if str(r.get("RecordName", "")).lower() == name.lower():
                target = r
                break
        if target:
            cur = (target.get("Data") or {}).get("Value")
            if cur == ipv6:
                return "unchanged"
            self.rpc(
                "UpdateRecord",
                {
                    "SiteId": site_id,
                    "RecordId": str(target.get("RecordId")),
                    "RecordName": name,
                    "Type": "A/AAAA",
                    "Proxied": "true",
                    "Ttl": "1",
                    "BizName": "api" if name.startswith("mp.") else "web",
                    "Data": json.dumps({"Value": ipv6}, separators=(",", ":")),
                },
                method="POST",
            )
            return "updated"
        self.rpc(
            "CreateRecord",
            {
                "SiteId": site_id,
                "RecordName": name,
                "Type": "A/AAAA",
                "Proxied": "true",
                "Ttl": "1",
                "BizName": "api" if name.startswith("mp.") else "web",
                "Data": json.dumps({"Value": ipv6}, separators=(",", ":")),
            },
            method="POST",
        )
        return "created"

    def ensure_origin(self, site_id: str, origin_domain: str, ddns_domain: str, port: int) -> str:
        rules = self.rpc("ListOriginRules", {"SiteId": site_id}, method="GET").get("Configs", [])
        rule_expr = f'http.host eq "{origin_domain}"'
        target = None
        for r in rules:
            if rule_expr.lower() in str(r.get("Rule", "")).lower():
                target = r
                break
        # 规则名必须站点内唯一；不同域名各用各的名字，避免 ConfigConflicts
        rule_name = "allinone-origin-" + hashlib.sha1(origin_domain.encode("utf-8")).hexdigest()[:10]
        params = {
            "SiteId": site_id,
            "RuleName": rule_name,
            "Rule": rule_expr,
            "OriginScheme": "http",
            "OriginHost": ddns_domain,
            "OriginHttpPort": str(port),
            "RuleEnable": "on",
        }
        if target:
            params["ConfigId"] = str(target.get("ConfigId"))
            if str(target.get("OriginHost")) == ddns_domain and str(target.get("OriginHttpPort")) == str(port) and str(target.get("OriginScheme")) == "http":
                return "unchanged"
            self.rpc("UpdateOriginRule", params, method="POST")
            return "updated"
        self.rpc("CreateOriginRule", params, method="POST")
        return "created"

    def sync(self, ipv6: str, ddns_domain: str, origin_domain: str, origin_port: int = 3000) -> dict:
        site = self.find_site(ddns_domain or origin_domain)
        site_id = str(site.get("SiteId"))
        site_name = str(site.get("SiteName"))
        # 确保 ddns 记录与回源域名记录都指向当前 IPv6
        result = {"site_id": site_id, "site_name": site_name, "ipv6": ipv6}
        result["ddns_record"] = self.ensure_record(site_id, ddns_domain, ipv6)
        result["ddns_cname"] = self.ensure_dns_cname(site, ddns_domain)
        if origin_domain and origin_domain.lower() != ddns_domain.lower():
            result["origin_record"] = self.ensure_record(site_id, origin_domain, ipv6)
            result["origin_cname"] = self.ensure_dns_cname(site, origin_domain)
        result["origin_rule"] = self.ensure_origin(site_id, origin_domain, ddns_domain, origin_port)
        return result

    # ---- 免费 SSL 证书 -------------------------------------------------
    @staticmethod
    def parse_cert_time(value) -> float:
        try:
            return datetime.strptime(str(value or "").strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
        except Exception:
            return 0.0

    @staticmethod
    def _domain_covered(domain: str, names) -> bool:
        domain = str(domain or "").strip().lower().rstrip(".")
        for raw in names:
            name = str(raw or "").strip().lower().rstrip(".")
            if not name:
                continue
            if name == domain:
                return True
            if name.startswith("*.") and domain.endswith(name[1:]) and domain.count(".") >= name.count("."):
                return True
        return False

    def _cert_names(self, cert: dict) -> list:
        text = str(cert.get("SAN") or cert.get("CommonName") or "")
        return [part.strip() for part in text.split(",") if part.strip()]

    def _cert_covers(self, cert: dict, domains: list) -> bool:
        names = self._cert_names(cert)
        return bool(names) and all(self._domain_covered(d, names) for d in domains)

    def list_certificates(self, site_id: str) -> list:
        result = self.rpc(
            "ListCertificates",
            {"SiteId": site_id, "PageNumber": 1, "PageSize": 100},
            method="GET",
        )
        return result.get("Result") or []

    def get_certificate(self, site_id: str, cert_id: str) -> tuple:
        result = self.rpc("GetCertificate", {"SiteId": site_id, "Id": cert_id}, method="GET")
        return str(result.get("Certificate") or ""), (result.get("Result") or {})

    def apply_certificate(self, site_id: str, domains: list) -> list:
        result = self.rpc(
            "ApplyCertificate",
            {
                "SiteId": site_id,
                "Domains": ",".join(domains),
                "Type": "lets_encrypt",
                "Algorithm": "ECDSA",
            },
            method="POST",
        )
        return result.get("Result") or []

    def _pick_cert(self, certs: list, domains: list, now: float):
        """返回 (有效证书, 申请中证书)，均按到期时间选最新。"""
        valid = []
        applying = []
        for cert in certs:
            if not self._cert_covers(cert, domains):
                continue
            status = str(cert.get("Status") or "")
            not_after = self.parse_cert_time(cert.get("NotAfter"))
            if status in ("OK", "Expiring") and not_after > now:
                valid.append((not_after, cert))
            elif status == "Applying":
                applying.append((self.parse_cert_time(cert.get("CreateTime")), cert))
        valid.sort(key=lambda item: item[0], reverse=True)
        applying.sort(key=lambda item: item[0], reverse=True)
        return (valid[0][1] if valid else None), (applying[0][1] if applying else None)

    def wait_certificate(self, site_id: str, cert_id: str, timeout: int = 90, interval: int = 3) -> tuple:
        import time as _time

        deadline = _time.time() + max(10, int(timeout))
        last = None
        while _time.time() < deadline:
            pem, info = self.get_certificate(site_id, cert_id)
            last = info
            status = str(info.get("Status") or "")
            if status in ("OK", "Expiring", "Issued"):
                return pem, info
            if status in ("ApplyFailed", "Canceled", "Expired"):
                message = info.get("ApplyMessage") or ("证书申请失败：%s" % status)
                raise AliyunESAError(str(message))
            _time.sleep(max(1, int(interval)))
        status = (last or {}).get("Status") or "Applying"
        message = (last or {}).get("ApplyMessage") or ""
        raise AliyunESAError(f"证书仍在申请中（{status}）{('：' + str(message)) if message else ''}，请稍后重试")

    def ensure_certificate(self, site_id: str, domains: list, renew_days: int = 30, force: bool = False, auto_renew: bool = True) -> dict:
        """确保域名有可用的免费证书，并返回证书 PEM 与元数据。

        - 有有效且不在续签窗口内的证书：直接返回，不重复申请
        - 到期/即将到期（<= renew_days）或 force=True：调用 ApplyCertificate 申请新证书
        - 已有 Applying：等待该申请完成，不重复提交
        """
        clean = []
        for d in domains or []:
            d = str(d or "").strip().lower().rstrip(".")
            if d and d not in clean:
                clean.append(d)
        if not clean:
            raise AliyunESAError("未配置证书域名")
        now = __import__("time").time()
        certs = self.list_certificates(site_id)
        valid, applying = self._pick_cert(certs, clean, now)
        days_left = None
        if valid:
            not_after = self.parse_cert_time(valid.get("NotAfter"))
            days_left = max(0, int((not_after - now) // 86400)) if not_after else None
            if not force and (not auto_renew or days_left is None or days_left > int(renew_days)):
                pem, info = self.get_certificate(site_id, str(valid.get("Id") or ""))
                return {
                    "action": "unchanged",
                    "certificate": info or valid,
                    "pem": pem,
                    "days_left": days_left,
                    "renew_days": int(renew_days),
                }
        cert_id = str(applying.get("Id") or "") if applying else ""
        new_applied = False
        if not cert_id:
            try:
                applied = self.apply_certificate(site_id, clean)
            except AliyunESAError as error:
                text = str(error)
                # 已有同域名申请（含 ESA 自动续签）时，改为等待已有申请
                if any(word in text.lower() for word in ("already", "已提交", "重复", "submitted", "applying")):
                    certs = self.list_certificates(site_id)
                    valid2, applying2 = self._pick_cert(certs, clean, now)
                    if applying2:
                        cert_id = str(applying2.get("Id") or "")
                    elif valid2:
                        pem, info = self.get_certificate(site_id, str(valid2.get("Id") or ""))
                        days = max(0, int((self.parse_cert_time(info.get("NotAfter")) - now) // 86400)) if info.get("NotAfter") else None
                        return {"action": "existing", "certificate": info or valid2, "pem": pem, "days_left": days, "renew_days": int(renew_days), "message": text}
                if not cert_id:
                    raise
            else:
                new_applied = True
                for item in applied:
                    if str(item.get("Domain") or "").strip().lower().rstrip(".") in clean:
                        cert_id = str(item.get("Id") or "")
                        break
                if not cert_id and applied:
                    cert_id = str(applied[0].get("Id") or "")
        if not cert_id:
            # 某些情况下 ApplyCertificate 不返回 Id，重新查询证书列表
            certs = self.list_certificates(site_id)
            valid2, applying2 = self._pick_cert(certs, clean, now)
            target = applying2 or valid2
            cert_id = str((target or {}).get("Id") or "")
        if not cert_id:
            raise AliyunESAError("申请免费证书成功但未找到证书 ID")
        pem, info = self.wait_certificate(site_id, cert_id)
        not_after = self.parse_cert_time(info.get("NotAfter"))
        days = max(0, int((not_after - now) // 86400)) if not_after else None
        return {
            "action": "renewed" if (force or (days_left is not None and days_left <= int(renew_days))) else ("applied" if new_applied else "existing"),
            "certificate": info,
            "pem": pem,
            "days_left": days,
            "renew_days": int(renew_days),
        }
