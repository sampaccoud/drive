import { Button, useModal } from "@gouvfr-lasuite/ui-components";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";

import { fetchAPI } from "@/features/api/fetchApi";
import { SpinnerPage } from "@/features/ui/components/spinner/SpinnerPage";

import { RemoveDeviceModal } from "./RemoveDeviceModal";
import { useState } from "react";
import { syncAge } from "./utils";

/** A desktop app signed in with this account on one computer (sprint 6, T094). */
export type Device = {
  id: string;
  device_id: string;
  /** Its system and the start of its id: Drive never knows the computer's name. */
  label: string;
  system: string;
  system_version: string;
  app_version: string;
  last_sync: string | null;
  sync_state: string;
  local_only: number;
  last_seen: string;
};

const useDevices = () =>
  useQuery({
    queryKey: ["devices"],
    queryFn: async (): Promise<Device[]> => (await fetchAPI("devices/")).json(),
  });

/** "My devices": the user's computers, their last sync, and Remove. */
export const Devices = () => {
  const { t, i18n } = useTranslation();
  const { data: devices, isPending } = useDevices();
  const queryClient = useQueryClient();
  const removeModal = useModal();
  const [removing, setRemoving] = useState<Device | null>(null);
  const remove = useMutation({
    mutationFn: (device: Device) =>
      fetchAPI(`devices/${device.id}/`, { method: "DELETE" }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["devices"] }),
  });

  if (isPending) {
    return <SpinnerPage />;
  }

  const when = (date: string | null) =>
    date
      ? new Intl.DateTimeFormat(i18n.language, {
          dateStyle: "medium",
          timeStyle: "short",
        }).format(new Date(date))
      : t("devices.never");

  return (
    <div className="drive__devices">
      <h1>{t("devices.title")}</h1>
      <p className="drive__devices__intro">{t("devices.intro")}</p>
      {!devices?.length ? (
        <p data-testid="devices-empty">{t("devices.empty")}</p>
      ) : (
        <table className="drive__devices__table">
          <thead>
            <tr>
              <th>{t("devices.device")}</th>
              <th>{t("devices.version")}</th>
              <th>{t("devices.last_sync")}</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {devices.map((device) => {
              const age = syncAge(device.last_sync);
              return (
                <tr key={device.id} data-testid="device">
                  <td>{device.label}</td>
                  <td>{device.app_version}</td>
                  <td>
                    <span className={`drive__devices__sync--${age}`}>
                      {when(device.last_sync)}
                    </span>
                    {age === "silent" && (
                      <div className="drive__devices__note">
                        {t("devices.silent")}
                      </div>
                    )}
                    {device.local_only > 0 && (
                      <div className="drive__devices__note">
                        {t("devices.local_only", { count: device.local_only })}
                      </div>
                    )}
                  </td>
                  <td>
                    <Button
                      variant="tertiary"
                      size="small"
                      onClick={() => {
                        setRemoving(device);
                        removeModal.open();
                      }}
                    >
                      {t("devices.remove")}
                    </Button>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
      {removeModal.isOpen && removing && (
        <RemoveDeviceModal
          {...removeModal}
          label={removing.label}
          onDecide={(decision) => {
            if (decision === "yes") {
              remove.mutate(removing);
            }
          }}
        />
      )}
    </div>
  );
};
