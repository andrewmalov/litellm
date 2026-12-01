"use client";

import { useQuery } from "@tanstack/react-query";
import { z } from "zod";
import { createApiClient } from "@/lib/http/client";
import { getGlobalLitellmHeaderName, getProxyBaseUrl } from "@/components/networking";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";

const organizationFields = {
  organization_id: z.string(),
  organization_alias: z.string().nullable(),
  max_budget: z.number().nullable(),
  spend: z.number(),
  remaining_budget: z.number().nullable(),
  budget_duration: z.string().nullable(),
  budget_reset_day: z.number().nullable(),
  budget_reset_at: z.iso.datetime({ offset: true }).nullable(),
  subscription_expired: z.boolean().optional(),
};
const summarySchema = z.object({ organizations: z.array(z.object(organizationFields)) });

const dollars = new Intl.NumberFormat("ru-RU", { minimumFractionDigits: 2, maximumFractionDigits: 4 });
const percentage = new Intl.NumberFormat("ru-RU", { style: "percent", maximumFractionDigits: 1 });
const moscowTimeOptions: Intl.DateTimeFormatOptions = {
  timeZone: "Europe/Moscow",
  day: "2-digit",
  month: "2-digit",
  year: "numeric",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hourCycle: "h23",
};
const moscowTime = new Intl.DateTimeFormat("ru-RU", moscowTimeOptions);
const client = createApiClient({ getBaseUrl: getProxyBaseUrl, getAuthHeaderName: getGlobalLitellmHeaderName });

interface Props {
  accessToken: string | null;
  userId: string | null;
}

export default function OrganizationBudgetCard({ accessToken, userId }: Props) {
  const options = {
    queryKey: ["organization-budget-summary", userId, accessToken],
    queryFn: async ({ signal }: { signal: AbortSignal }) => {
      const response = await client.get<unknown>("/organization/budget-summary", { accessToken, signal });
      return summarySchema.parse(response);
    },
    enabled: Boolean(accessToken && userId),
    gcTime: 0,
    staleTime: 0,
    retry: false,
    refetchOnMount: "always" as const,
    refetchOnWindowFocus: "always" as const,
    refetchInterval: 60_000,
    placeholderData: undefined,
  };
  const summary = useQuery(options);

  if (!accessToken || !userId) return null;
  if (summary.isPending) {
    return (
      <div role="status" aria-live="polite">
        <span className="text-sm text-muted-foreground">Загрузка бюджета организации</span>
        <Skeleton className="mt-2 h-24 w-full" />
      </div>
    );
  }
  if (summary.isError) {
    return (
      <p role="alert" className="text-sm text-destructive">
        Не удалось загрузить бюджет организации
      </p>
    );
  }
  if (!summary.data.organizations.length) return null;

  return (
    <div className="grid gap-4">
      {summary.data.organizations.map((organization) => {
        const weekly = organization.budget_duration === "7d";
        const balance = organization.subscription_expired ? 0 : organization.remaining_budget;
        const fraction =
          organization.max_budget && balance !== null ? Math.min(1, Math.max(0, balance / organization.max_budget)) : 0;
        return (
          <Card key={organization.organization_id} size="sm">
            <CardHeader>
              <CardTitle>
                <h2>{weekly ? "Недельный лимит" : "Бюджет организации"}</h2>
              </CardTitle>
              <p className="text-sm text-muted-foreground">
                {organization.organization_alias || organization.organization_id}
              </p>
            </CardHeader>
            <CardContent className="space-y-4">
              {organization.max_budget === null || balance === null ? (
                <p className="text-sm text-muted-foreground">Без лимита</p>
              ) : (
                <div className="space-y-2">
                  <p className="text-3xl font-semibold tabular-nums">{percentage.format(fraction)}</p>
                  <div
                    role="meter"
                    aria-label="Остаток лимита"
                    aria-valuemin={0}
                    aria-valuemax={100}
                    aria-valuenow={fraction * 100}
                    aria-valuetext={percentage.format(fraction)}
                    className="h-3 overflow-hidden rounded-full bg-muted"
                  >
                    <div className="h-full rounded-full bg-primary" style={{ width: `${fraction * 100}%` }} />
                  </div>
                  <p className="text-xs tabular-nums text-muted-foreground">
                    Осталось {dollars.format(balance)} из {dollars.format(organization.max_budget)} USD
                  </p>
                </div>
              )}
              {organization.subscription_expired ? (
                <p className="text-sm text-destructive">Срок действия закончился. Ожидается продление</p>
              ) : (
                organization.max_budget !== null &&
                organization.spend >= organization.max_budget && (
                  <p className="text-sm text-destructive">Запросы заблокированы: бюджет исчерпан</p>
                )
              )}
              {!organization.subscription_expired && (
                <div className="text-sm text-muted-foreground">
                  {organization.budget_reset_at ? (
                    <>
                      Бюджет обновится:{" "}
                      <time dateTime={organization.budget_reset_at}>
                        {moscowTime.format(new Date(organization.budget_reset_at))} МСК
                      </time>
                    </>
                  ) : (
                    "Автоматический сброс не настроен"
                  )}
                </div>
              )}
            </CardContent>
          </Card>
        );
      })}
    </div>
  );
}
