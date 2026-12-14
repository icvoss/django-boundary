"""A Django admin site over boundary_testapp, for the all_tenants() tests (issue #95).

Shaped to reach every place Django's admin reads ``_default_manager``
directly, which a ModelAdmin cannot override:

- ``InvoiceAdmin.list_filter = ["booking"]`` is a ``RelatedFieldListFilter``
  on a tenant FK, whose choices come from ``Field.get_choices()`` on
  ``Booking._default_manager``.
- ``BookingAdmin``'s ``InvoiceInline`` is a tenant-model inline: the formset
  builds each form's hidden pk field from ``Invoice._default_manager``, and
  the ``corrected_by`` self-FK's choices from the same manager.

A dedicated ``AdminSite`` rather than the default one, so nothing is
registered at import time on the global site the rest of the suite never
installs.
"""

from boundary_testapp.models import Booking, Invoice
from django.contrib import admin

site = admin.AdminSite(name="boundary_test_admin")


class InvoiceInline(admin.TabularInline):
    model = Invoice
    fk_name = "booking"
    extra = 1


class BookingAdmin(admin.ModelAdmin):
    inlines = [InvoiceInline]


class InvoiceAdmin(admin.ModelAdmin):
    list_filter = ["booking"]


site.register(Booking, BookingAdmin)
site.register(Invoice, InvoiceAdmin)
