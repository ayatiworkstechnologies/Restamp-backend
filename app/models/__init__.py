from __future__ import annotations
# RESTAMP Phase 1 — SQLAlchemy DB Models (approved architecture only)
# Design-only upstream: RESTAMP_DATABASE_ARCHITECTURE_V2.4.2_FINAL.md
# No APIs, auth flows, payments, business services, AI, chat, site visits,
# negotiation, broker push/feed, or extra tables/columns created.
from .users import User, UserLocation
from .account_deletion import AccountDeletionRequest, MediaCleanupTask
from .auth import AuthIdentity
from .roles import UserCurrentRole, RoleHistory, UserRole, AdminAccount, AdminCredential
from .locations import State, City, District, Taluk, Village, Locality, Postcode, LocalityAlias
from .contact_credits import ContactCreditAccount, ContactCreditLedger, PropertyContactUnlock
from .billing import AgentPinPricing, DealerAreaCheckoutItem, DealerAreaSubscription, DealerFreePinGrant, DealerPinSubscription, FreePlanAllowance, Plan, PlanVersion, Payment, PaymentRefund, PaymentWebhookEvent, Subscription, Entitlement
from .properties import PhysicalProperty, PropertyListing, Verification, PropertyMedia, PropertyDocument, RentTerms, AmenityMaster, ListingAmenity, ListingDraft
from .enquiries import Enquiry, ActiveEnquiry, EnquiryMessage, LeadNote
from .visits import PropertyVisit
from .brokers import BrokerPostcodeAccessCurrent, BrokerPostcodeAccessHistory
from .logs import ContactRevealAudit, ActivityLog, AuditLog
from .conversations import Conversation, Message, ConversationReadState
from .saved import SavedProperty
from .viewed import ViewedProperty
from .notifications import Notification
from .email import UserEmail, EmailVerificationCode, EmailOutbox
from .invoices import Invoice, InvoiceDelivery, InvoiceTemplate
from .admin_notifications import AdminNotificationCampaign, AdminNotificationDelivery
from .push import PushDevice, PushPreference, PushOutbox, PushDelivery
from .rate_limit import RateLimitWindow
from .location_master import LocationMasterRecord, AgentLocationGroup, LocationMasterState, LocationPublishLog, DealerCoverageState, DealerCoverageDistrict, DistrictMaster
__all__ = [
    "LocationMasterRecord","AgentLocationGroup","LocationMasterState","LocationPublishLog","DealerCoverageState","DealerCoverageDistrict","DistrictMaster","DealerAreaSubscription","DealerAreaCheckoutItem",
    "User","UserLocation","AccountDeletionRequest","MediaCleanupTask","AuthIdentity","UserCurrentRole","RoleHistory","UserRole","AdminAccount","AdminCredential",
    "State","City","District","Taluk","Village","Locality","Postcode","LocalityAlias",
    "ContactCreditAccount","ContactCreditLedger","PropertyContactUnlock",
    "AgentPinPricing","DealerFreePinGrant","DealerPinSubscription","FreePlanAllowance","Plan","PlanVersion","Payment","PaymentRefund","PaymentWebhookEvent","Subscription","Entitlement",
    "PhysicalProperty","PropertyListing","Verification","PropertyMedia","PropertyDocument",
    "RentTerms","AmenityMaster","ListingAmenity","ListingDraft",
    "Enquiry","ActiveEnquiry","EnquiryMessage","LeadNote",
    "PropertyVisit",
    "BrokerPostcodeAccessCurrent","BrokerPostcodeAccessHistory",
    "ContactRevealAudit","ActivityLog","AuditLog",
    "Conversation","Message","ConversationReadState",
    "SavedProperty",
    "ViewedProperty",
    "Notification",
    "UserEmail","EmailVerificationCode","EmailOutbox",
    "Invoice","InvoiceDelivery","InvoiceTemplate",
    "AdminNotificationCampaign","AdminNotificationDelivery",
    "PushDevice","PushPreference","PushOutbox","PushDelivery",
    "RateLimitWindow",
]
from .users import Base, User
from .refresh_tokens import RefreshToken  # Phase 6: refresh-token model
