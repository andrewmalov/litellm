ALTER TABLE "LiteLLM_OrganizationTable"
    ADD COLUMN "subscription_expires_at" TIMESTAMP(3),
    ADD COLUMN "subscription_billing_day" INTEGER;
