"""Nautobot-side DiffSync model definitions for Infoblox Universal DDI integration.

These subclasses add ORM persistence on top of the shared `diffsync/models/base.py`
definitions, including safe-delete (status+tag instead of hard delete, IP Fabric style)
and the DNS fallback behavior documented in the design doc: when `nautobot-dns-models`
is not installed, A/AAAA records fall back to setting `IPAddress.dns_name`, PTR records
are a no-op, and CNAME records are skipped with a warning log.
"""

from django.core.exceptions import ObjectDoesNotExist
from django.db.models import Q
from nautobot.extras.models import Status, Tag

from nautobot_ssot.utils import validate_dns_models_installed

from ...constant import DNS_OWNER_FIELD
from . import base

SAFE_DELETE_STATUS = "Deprecated"
SAFE_DELETE_TAG = "SSoT Safe Delete"
SYNC_TAG_PREFIX = "SSoT Synced from "


def get_conflicting_ownership_tags(instance, sync_tag=None):
    """Return the SSoT ownership tags on `instance` that belong to another system, plus any Safe Delete tag."""
    tags = instance.tags.filter(Q(name__startswith=SYNC_TAG_PREFIX) | Q(name=SAFE_DELETE_TAG))
    if sync_tag is not None:
        tags = tags.exclude(pk=sync_tag.pk)
    return list(tags)


def claim_ownership(instance, sync_tag):
    """Make `sync_tag` the only SSoT ownership marker on `instance`; Infoblox Universal DDI is the source of truth."""
    instance.tags.remove(*get_conflicting_ownership_tags(instance, sync_tag))
    instance.tags.add(sync_tag)


def _safe_delete_or_hard_delete(instance, safe_delete_mode):
    """Either mark `instance` deprecated+tagged, or hard-delete it, based on `safe_delete_mode`."""
    if not safe_delete_mode:
        instance.delete()
        return
    try:
        instance.status = Status.objects.get(name=SAFE_DELETE_STATUS)
    except ObjectDoesNotExist:
        pass
    instance.validated_save()
    tag, _ = Tag.objects.get_or_create(name=SAFE_DELETE_TAG, defaults={"name": SAFE_DELETE_TAG})
    instance.tags.add(tag)


def _get_or_create_dns_view(view_name):
    """Resolve a DNSView by name, creating it if needed. Returns None if `view_name` is blank."""
    if not view_name:
        return None
    from nautobot_dns_models.models import DNSView  # pylint: disable=import-outside-toplevel

    view, _ = DNSView.objects.get_or_create(name=view_name)
    return view


class Prefix(base.Prefix):
    """Nautobot ORM-backed Prefix model."""

    @classmethod
    def create(cls, adapter, ids, attrs):
        """Create a Prefix in Nautobot."""
        from nautobot.ipam.models import Namespace  # pylint: disable=import-outside-toplevel
        from nautobot.ipam.models import Prefix as OrmPrefix

        namespace = Namespace.objects.get(name=ids["namespace"])
        status = Status.objects.get(name=attrs.get("status", "Active"))
        # A pre-existing prefix (e.g. created by another system) is taken over rather than duplicated.
        prefix = OrmPrefix.objects.filter(prefix=ids["network"], namespace=namespace).first()
        if prefix is None:
            prefix = OrmPrefix(prefix=ids["network"], namespace=namespace)
        prefix.type = attrs.get("prefix_type", "network")
        prefix.description = attrs.get("description") or ""
        prefix.status = status
        prefix.validated_save()
        claim_ownership(prefix, adapter.sync_tag)
        return super().create(adapter, ids, attrs)

    def update(self, attrs):
        """Update a Prefix in Nautobot."""
        from nautobot.ipam.models import Namespace  # pylint: disable=import-outside-toplevel
        from nautobot.ipam.models import Prefix as OrmPrefix

        namespace = Namespace.objects.get(name=self.namespace)
        prefix = OrmPrefix.objects.get(prefix=self.network, namespace=namespace)
        if "prefix_type" in attrs:
            prefix.type = attrs["prefix_type"]
        if "description" in attrs:
            prefix.description = attrs["description"] or ""
        if "status" in attrs:
            prefix.status = Status.objects.get(name=attrs["status"])
        prefix.validated_save()
        return super().update(attrs)

    def delete(self):
        """Delete (or safe-delete) a Prefix from Nautobot."""
        from nautobot.ipam.models import Namespace  # pylint: disable=import-outside-toplevel
        from nautobot.ipam.models import Prefix as OrmPrefix

        namespace = Namespace.objects.get(name=self.namespace)
        prefix = OrmPrefix.objects.get(prefix=self.network, namespace=namespace)
        _safe_delete_or_hard_delete(prefix, self.adapter.config.safe_delete_mode)
        return super().delete()


class IPAddress(base.IPAddress):
    """Nautobot ORM-backed IPAddress model."""

    @classmethod
    def create(cls, adapter, ids, attrs):
        """Create an IPAddress in Nautobot."""
        from nautobot.ipam.models import IPAddress as OrmIPAddress  # pylint: disable=import-outside-toplevel
        from nautobot.ipam.models import Namespace  # pylint: disable=import-outside-toplevel

        status = Status.objects.get(name=attrs.get("status", "Active"))
        # IPAddress has no `namespace_id` field; `namespace` is a constructor-only kwarg
        # that auto-resolves `parent` (the containing Prefix) during clean().
        namespace = Namespace.objects.get(pk=adapter.namespace_id)
        # A host can exist only once per parent Prefix regardless of its mask, so an existing record with a
        # different mask (or another system's tags) is taken over rather than duplicated.
        ipaddr = OrmIPAddress.objects.filter(host=ids["address"], parent__namespace=namespace).first()
        if ipaddr is None:
            ipaddr = OrmIPAddress(address=f"{ids['address']}/{ids['prefix_length']}", namespace=namespace)
        else:
            ipaddr.mask_length = ids["prefix_length"]
        ipaddr.description = attrs.get("description") or ""
        ipaddr.dns_name = attrs.get("dns_name") or ""
        ipaddr.status = status
        ipaddr.validated_save()
        claim_ownership(ipaddr, adapter.sync_tag)
        return super().create(adapter, ids, attrs)

    def update(self, attrs):
        """Update an IPAddress in Nautobot."""
        from nautobot.ipam.models import IPAddress as OrmIPAddress  # pylint: disable=import-outside-toplevel

        ipaddr = OrmIPAddress.objects.get(
            address=f"{self.address}/{self.prefix_length}", parent__namespace_id=self.adapter.namespace_id
        )
        if "description" in attrs:
            ipaddr.description = attrs["description"] or ""
        if "dns_name" in attrs:
            ipaddr.dns_name = attrs["dns_name"] or ""
        if "status" in attrs:
            ipaddr.status = Status.objects.get(name=attrs["status"])
        ipaddr.validated_save()
        return super().update(attrs)

    def delete(self):
        """Delete (or safe-delete) an IPAddress from Nautobot."""
        from nautobot.ipam.models import IPAddress as OrmIPAddress  # pylint: disable=import-outside-toplevel

        ipaddr = OrmIPAddress.objects.filter(
            host=self.address, mask_length=self.prefix_length, parent__namespace_id=self.adapter.namespace_id
        ).first()
        if ipaddr is None:
            # The same host was re-masked in place by `create()` earlier in this sync.
            self.adapter.job.logger.warning(
                f"IP Address {self.address}/{self.prefix_length} no longer exists with that mask; nothing to delete."
            )
            return super().delete()
        _safe_delete_or_hard_delete(ipaddr, self.adapter.config.safe_delete_mode)
        return super().delete()


class IPAddressRange(base.IPAddressRange):
    """Nautobot ORM-backed IPAddressRange model."""

    @classmethod
    def create(cls, adapter, ids, attrs):
        """Create an IPAddressRange in Nautobot."""
        from nautobot.ipam.models import IPAddressRange as OrmIPAddressRange  # pylint: disable=import-outside-toplevel
        from nautobot.ipam.models import Namespace  # pylint: disable=import-outside-toplevel

        status = Status.objects.get(name=attrs.get("status", "Active"))
        namespace = Namespace.objects.get(pk=adapter.namespace_id)
        ip_range = OrmIPAddressRange(
            start_address=ids["start_address"],
            end_address=attrs["end_address"],
            namespace=namespace,
            name=attrs.get("name") or "",
            description=attrs.get("description") or "",
            status=status,
        )
        ip_range.validated_save()
        ip_range.tags.add(adapter.sync_tag)
        return super().create(adapter, ids, attrs)

    def update(self, attrs):
        """Update an IPAddressRange in Nautobot."""
        from nautobot.ipam.models import IPAddressRange as OrmIPAddressRange  # pylint: disable=import-outside-toplevel

        ip_range = OrmIPAddressRange.objects.get(
            start_address=self.start_address, parent__namespace_id=self.adapter.namespace_id
        )
        if "end_address" in attrs:
            ip_range.end_address = attrs["end_address"]
        if "name" in attrs:
            ip_range.name = attrs["name"] or ""
        if "description" in attrs:
            ip_range.description = attrs["description"] or ""
        if "status" in attrs:
            ip_range.status = Status.objects.get(name=attrs["status"])
        ip_range.validated_save()
        return super().update(attrs)

    def delete(self):
        """Delete (or safe-delete) an IPAddressRange from Nautobot."""
        from nautobot.ipam.models import IPAddressRange as OrmIPAddressRange  # pylint: disable=import-outside-toplevel

        ip_range = OrmIPAddressRange.objects.get(
            start_address=self.start_address, parent__namespace_id=self.adapter.namespace_id
        )
        _safe_delete_or_hard_delete(ip_range, self.adapter.config.safe_delete_mode)
        return super().delete()


def _owned_dns_zone(model, adapter, name, view):
    zone = model.objects.filter(name=name, dns_view__name=view, **adapter.dns_owner_filter).first()
    if zone is None:
        adapter.job.logger.warning("DNS zone %s in view %s is unavailable for this configuration.", name, view)
    return zone


class DnsZone(base.DnsZone):
    """Nautobot ORM-backed DNS Zone model.

    No-op when `nautobot-dns-models` is not installed, since Nautobot core has no
    object representing a bare DNS zone.
    """

    @classmethod
    def create(cls, adapter, ids, attrs):
        """Create a DNSZone in Nautobot, if `nautobot-dns-models` is installed."""
        if validate_dns_models_installed():
            from nautobot_dns_models.models import DNSZone as OrmDNSZone  # pylint: disable=import-outside-toplevel

            # `ttl` is NOT NULL on DNSZone; omit it from defaults (letting the model's own
            # default apply) rather than forcing an explicit None when the source has no TTL.
            if not ids["view"]:
                return None
            owner = str(adapter.config.pk)
            defaults = {"_custom_field_data": {DNS_OWNER_FIELD: owner}}
            if attrs.get("ttl") is not None:
                defaults["ttl"] = attrs["ttl"]
            # dns_view is part of the real (name, dns_view) uniqueness - included in the lookup,
            # not just defaults, so distinct per-view zones are matched/created correctly.
            lookup = {"name": ids["name"]}
            dns_view = _get_or_create_dns_view(ids["view"])
            if dns_view is not None:
                lookup["dns_view"] = dns_view
            try:
                zone, _ = OrmDNSZone.objects.get_or_create(defaults=defaults, **lookup)
                if zone._custom_field_data.get(DNS_OWNER_FIELD) != owner:
                    adapter.job.logger.warning(
                        "DNS zone %s in view %s is unowned or owned by another configuration. Skipping.",
                        ids["name"],
                        ids["view"],
                    )
                    return None
                zone.tags.add(adapter.sync_tag)
            except Exception as error:  # pylint: disable=broad-except
                # Guard against unexpected AuthZone name collisions within the same DNS View
                # rather than letting an unhandled IntegrityError abort the whole sync.
                adapter.job.logger.error("Failed to create DNS Zone %s: %s. Skipping.", ids["name"], error)
                return None
        else:
            adapter.job.logger.debug(
                "nautobot-dns-models not installed; skipping DNS Zone %s (no-op in fallback mode).", ids["name"]
            )
        return super().create(adapter, ids, attrs)

    def update(self, attrs):
        """Update a DNSZone in Nautobot, if `nautobot-dns-models` is installed."""
        if validate_dns_models_installed():
            from nautobot_dns_models.models import DNSZone as OrmDNSZone  # pylint: disable=import-outside-toplevel

            zone = _owned_dns_zone(OrmDNSZone, self.adapter, self.name, self.view)
            if zone:
                update_fields = []
                if attrs.get("ttl") is not None and zone.ttl != attrs["ttl"]:
                    zone.ttl = attrs["ttl"]
                    update_fields.append("ttl")
                if update_fields:
                    # Bypass full_clean(): pre-existing zones may carry legacy required-field
                    # gaps (soa_mname/soa_rname/filename) or wire-format-invalid (trailing-dot)
                    # names that predate validation on this path - not in scope for this sync.
                    zone.save(update_fields=update_fields)
        return super().update(attrs)

    def delete(self):
        """Delete (or safe-delete) a DNSZone from Nautobot, if `nautobot-dns-models` is installed."""
        if validate_dns_models_installed():
            from nautobot_dns_models.models import DNSZone as OrmDNSZone  # pylint: disable=import-outside-toplevel

            zone = _owned_dns_zone(OrmDNSZone, self.adapter, self.name, self.view)
            if zone:
                if not self.adapter.config.safe_delete_mode and any(
                    relation.related_model._base_manager.filter(zone=zone).exists()
                    for relation in zone._meta.related_objects
                    if relation.one_to_many and relation.field.name == "zone"
                ):
                    self.adapter.job.logger.warning("DNS zone %s still has records. Skipping hard deletion.", zone)
                    return None
                _safe_delete_or_hard_delete(zone, self.adapter.config.safe_delete_mode)
        return super().delete()


def _update_dns_record_ttl(model, record, attrs, **identity):
    """Persist the TTL override for a tagged record in a zone owned by this configuration."""
    if "ttl" not in attrs:
        return
    instance = model.objects.filter(
        name=record.name,
        zone__name=record.zone,
        zone__dns_view__name=record.view,
        tags=record.adapter.sync_tag,
        **record.adapter.dns_record_owner_filter,
        **identity,
    ).first()
    if instance is not None and instance._ttl != attrs["ttl"]:
        instance._ttl = attrs["ttl"]
        instance.save(update_fields=["_ttl"])


class DnsARecord(base.DnsARecord):
    """Nautobot ORM-backed DNS A record model.

    Falls back to setting `IPAddress.dns_name` when `nautobot-dns-models` is not installed.
    """

    @classmethod
    def create(cls, adapter, ids, attrs):
        """Create an ARecord in Nautobot, or fall back to `IPAddress.dns_name`."""
        if validate_dns_models_installed():
            from nautobot.ipam.models import IPAddress as OrmIPAddress  # pylint: disable=import-outside-toplevel
            from nautobot_dns_models.models import ARecord, DNSZone  # pylint: disable=import-outside-toplevel

            zone = _owned_dns_zone(DNSZone, adapter, ids["zone"], ids["view"])
            ip_address = OrmIPAddress.objects.filter(
                host=ids["address"], parent__namespace_id=adapter.namespace_id
            ).first()
            if zone is None:
                return None
            if ip_address:
                defaults = {}
                if attrs.get("ttl") is not None:
                    defaults["_ttl"] = attrs["ttl"]
                try:
                    record, _ = ARecord.objects.get_or_create(
                        name=ids["name"], zone=zone, ip_address=ip_address, defaults=defaults
                    )
                    record.tags.add(adapter.sync_tag)
                except Exception as error:  # pylint: disable=broad-except
                    adapter.job.logger.error("Failed to create DNS A record %s: %s. Skipping.", ids["name"], error)
        else:
            from nautobot.ipam.models import IPAddress as OrmIPAddress  # pylint: disable=import-outside-toplevel

            OrmIPAddress.objects.filter(host=ids["address"], parent__namespace_id=adapter.namespace_id).update(
                dns_name=ids["name"]
            )
        return super().create(adapter, ids, attrs)

    def update(self, attrs):
        """Persist changes to the DNS record's TTL override."""
        if validate_dns_models_installed():
            from nautobot_dns_models.models import ARecord  # pylint: disable=import-outside-toplevel

            _update_dns_record_ttl(
                ARecord,
                self,
                attrs,
                ip_address__host=self.address,
                ip_address__parent__namespace_id=self.adapter.namespace_id,
            )
        return super().update(attrs)

    def delete(self):
        """Delete an ARecord, or no-op the `dns_name` fallback (handled by safe-delete of the IPAddress itself)."""
        if validate_dns_models_installed():
            from nautobot_dns_models.models import ARecord  # pylint: disable=import-outside-toplevel

            record = ARecord.objects.filter(
                name=self.name,
                zone__name=self.zone,
                zone__dns_view__name=self.view,
                ip_address__host=self.address,
                **self.adapter.dns_record_owner_filter,
            ).first()
            if record:
                _safe_delete_or_hard_delete(record, self.adapter.config.safe_delete_mode)
        return super().delete()


class DnsAaaaRecord(base.DnsAaaaRecord):
    """Nautobot ORM-backed DNS AAAA record model.

    Falls back to setting `IPAddress.dns_name` when `nautobot-dns-models` is not installed.
    """

    @classmethod
    def create(cls, adapter, ids, attrs):
        """Create an AAAARecord in Nautobot, or fall back to `IPAddress.dns_name`."""
        if validate_dns_models_installed():
            from nautobot.ipam.models import IPAddress as OrmIPAddress  # pylint: disable=import-outside-toplevel
            from nautobot_dns_models.models import AAAARecord, DNSZone  # pylint: disable=import-outside-toplevel

            zone = _owned_dns_zone(DNSZone, adapter, ids["zone"], ids["view"])
            ip_address = OrmIPAddress.objects.filter(
                host=ids["address"], parent__namespace_id=adapter.namespace_id
            ).first()
            if zone is None:
                return None
            if ip_address:
                defaults = {}
                if attrs.get("ttl") is not None:
                    defaults["_ttl"] = attrs["ttl"]
                try:
                    record, _ = AAAARecord.objects.get_or_create(
                        name=ids["name"], zone=zone, ip_address=ip_address, defaults=defaults
                    )
                    record.tags.add(adapter.sync_tag)
                except Exception as error:  # pylint: disable=broad-except
                    adapter.job.logger.error("Failed to create DNS AAAA record %s: %s. Skipping.", ids["name"], error)
        else:
            from nautobot.ipam.models import IPAddress as OrmIPAddress  # pylint: disable=import-outside-toplevel

            OrmIPAddress.objects.filter(host=ids["address"], parent__namespace_id=adapter.namespace_id).update(
                dns_name=ids["name"]
            )
        return super().create(adapter, ids, attrs)

    def update(self, attrs):
        """Persist changes to the DNS record's TTL override."""
        if validate_dns_models_installed():
            from nautobot_dns_models.models import AAAARecord  # pylint: disable=import-outside-toplevel

            _update_dns_record_ttl(
                AAAARecord,
                self,
                attrs,
                ip_address__host=self.address,
                ip_address__parent__namespace_id=self.adapter.namespace_id,
            )
        return super().update(attrs)

    def delete(self):
        """Delete an AAAARecord, or no-op the `dns_name` fallback."""
        if validate_dns_models_installed():
            from nautobot_dns_models.models import AAAARecord  # pylint: disable=import-outside-toplevel

            record = AAAARecord.objects.filter(
                name=self.name,
                zone__name=self.zone,
                zone__dns_view__name=self.view,
                ip_address__host=self.address,
                **self.adapter.dns_record_owner_filter,
            ).first()
            if record:
                _safe_delete_or_hard_delete(record, self.adapter.config.safe_delete_mode)
        return super().delete()


class DnsCnameRecord(base.DnsCnameRecord):
    """Nautobot ORM-backed DNS CNAME record model.

    Not representable without `nautobot-dns-models` - skipped with a warning log in fallback mode.
    """

    @classmethod
    def create(cls, adapter, ids, attrs):
        """Create a CNAMERecord in Nautobot, or skip with a warning if unsupported."""
        if validate_dns_models_installed():
            from nautobot_dns_models.models import CNAMERecord, DNSZone  # pylint: disable=import-outside-toplevel

            zone = _owned_dns_zone(DNSZone, adapter, ids["zone"], ids["view"])
            if zone is None:
                return None
            defaults = {}
            if attrs.get("ttl") is not None:
                defaults["_ttl"] = attrs["ttl"]
            try:
                record, _ = CNAMERecord.objects.get_or_create(
                    name=ids["name"], alias=ids["alias"], zone=zone, defaults=defaults
                )
                record.tags.add(adapter.sync_tag)
            except Exception as error:  # pylint: disable=broad-except
                adapter.job.logger.error("Failed to create DNS CNAME record %s: %s. Skipping.", ids["name"], error)
        else:
            adapter.job.logger.warning(
                "nautobot-dns-models not installed; skipping CNAME record %s -> %s (not representable "
                "via IPAddress.dns_name).",
                ids["name"],
                ids["alias"],
            )
        return super().create(adapter, ids, attrs)

    def update(self, attrs):
        """Persist changes to the DNS record's TTL override."""
        if validate_dns_models_installed():
            from nautobot_dns_models.models import CNAMERecord  # pylint: disable=import-outside-toplevel

            _update_dns_record_ttl(CNAMERecord, self, attrs, alias=self.alias)
        return super().update(attrs)

    def delete(self):
        """Delete a CNAMERecord, if `nautobot-dns-models` is installed."""
        if validate_dns_models_installed():
            from nautobot_dns_models.models import CNAMERecord  # pylint: disable=import-outside-toplevel

            record = CNAMERecord.objects.filter(
                name=self.name, alias=self.alias, zone__name=self.zone, zone__dns_view__name=self.view,
                **self.adapter.dns_record_owner_filter,
            ).first()
            if record:
                _safe_delete_or_hard_delete(record, self.adapter.config.safe_delete_mode)
        return super().delete()


class DnsPtrRecord(base.DnsPtrRecord):
    """Nautobot ORM-backed DNS PTR record model.

    No-op fallback (the forward name already satisfies `dns_name`) when `nautobot-dns-models` is not installed.
    """

    @classmethod
    def create(cls, adapter, ids, attrs):
        """Create a PTRRecord in Nautobot, if `nautobot-dns-models` is installed."""
        if validate_dns_models_installed():
            from nautobot_dns_models.models import DNSZone, PTRRecord  # pylint: disable=import-outside-toplevel

            zone = _owned_dns_zone(DNSZone, adapter, ids["zone"], ids["view"])
            if zone is None:
                return None
            defaults = {}
            if attrs.get("ttl") is not None:
                defaults["_ttl"] = attrs["ttl"]
            try:
                record, _ = PTRRecord.objects.get_or_create(
                    name=ids["name"], ptrdname=ids["ptrdname"], zone=zone, defaults=defaults
                )
                record.tags.add(adapter.sync_tag)
            except Exception as error:  # pylint: disable=broad-except
                adapter.job.logger.error("Failed to create DNS PTR record %s: %s. Skipping.", ids["name"], error)
        else:
            adapter.job.logger.debug(
                "nautobot-dns-models not installed; skipping PTR record %s (no-op in fallback mode).", ids["name"]
            )
        return super().create(adapter, ids, attrs)

    def update(self, attrs):
        """Persist changes to the DNS record's TTL override."""
        if validate_dns_models_installed():
            from nautobot_dns_models.models import PTRRecord  # pylint: disable=import-outside-toplevel

            _update_dns_record_ttl(PTRRecord, self, attrs, ptrdname=self.ptrdname)
        return super().update(attrs)

    def delete(self):
        """Delete a PTRRecord, if `nautobot-dns-models` is installed."""
        if validate_dns_models_installed():
            from nautobot_dns_models.models import PTRRecord  # pylint: disable=import-outside-toplevel

            record = PTRRecord.objects.filter(
                name=self.name, ptrdname=self.ptrdname, zone__name=self.zone, zone__dns_view__name=self.view,
                **self.adapter.dns_record_owner_filter,
            ).first()
            if record:
                _safe_delete_or_hard_delete(record, self.adapter.config.safe_delete_mode)
        return super().delete()
