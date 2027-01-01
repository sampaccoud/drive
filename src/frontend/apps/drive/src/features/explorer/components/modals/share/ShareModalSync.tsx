import { useState } from "react";
import {
  Button,
  MenuItem,
  Modal,
  ModalSize,
  useCunningham,
  useModal,
} from "@gouvfr-lasuite/ui-components";
import { Ban, Computer, More } from "@gouvfr-lasuite/ui-components/icons";
import { useTranslation } from "react-i18next";
import { Item } from "@/features/drivers/types";
import { ItemActionDropdown } from "@/features/explorer/components/item-actions/ItemActionDropdown";
import { useMutationUpdateSyncConfiguration } from "@/features/explorer/hooks/useMutations";
import { useItemSyncConfiguration } from "@/features/explorer/hooks/useQueries";

/** Its owners and administrators may forbid synchronizing an item with the desktop app. */
const useSyncConfiguration = (item?: Item) => {
  const canConfigure = !!item?.abilities.sync_configuration;
  const { data } = useItemSyncConfiguration(item?.id ?? "", {
    enabled: canConfigure,
  });
  return canConfigure ? data : undefined;
};

/** The title of the members in the share modal, and behind three dots what few people need. */
export const ShareModalMembersTitle = ({
  item,
  count,
}: {
  item?: Item;
  count: number;
}) => {
  const { t } = useCunningham();
  return (
    <span className="share-modal-members-title">
      {count > 0 &&
        t(
          `components.share.members.title_${count > 1 ? "plural" : "singular"}`,
          { count },
        )}
      {item && <ShareModalMenu item={item} />}
    </span>
  );
};

const ShareModalMenu = ({ item }: { item: Item }) => {
  const { t } = useTranslation();
  const [isOpen, setIsOpen] = useState(false);
  const confirmation = useModal();
  const configuration = useSyncConfiguration(item);
  const { mutateAsync: updateSync, isPending } =
    useMutationUpdateSyncConfiguration();

  if (!configuration) {
    return null;
  }

  const update = async (forbidden: boolean) => {
    try {
      await updateSync({ itemId: item.id, sync_forbidden: forbidden });
      confirmation.close();
    } catch {
      // The error is shown by the application's own handler.
    }
  };

  const menuItems: MenuItem[] = [
    {
      icon: <Ban />,
      label: t("explorer.actions.share.sync.forbid"),
      testId: "share-sync-menu-item",
      isHidden: configuration.sync_forbidden,
      callback: confirmation.open,
    },
    {
      icon: <Computer />,
      label: t("explorer.actions.share.sync.allow"),
      testId: "share-sync-menu-item",
      isHidden: !configuration.sync_forbidden,
      callback: () => void update(false),
    },
  ];

  return (
    <>
      <ItemActionDropdown
        menuItems={menuItems}
        isOpen={isOpen}
        setIsOpen={setIsOpen}
        trigger={
          <Button
            variant="tertiary"
            onClick={() => setIsOpen(!isOpen)}
            aria-label={t("explorer.actions.share.sync.more")}
            icon={<More size={16} aria-hidden="true" />}
            size="nano"
          />
        }
      />
      {confirmation.isOpen && (
        <Modal
          {...confirmation}
          title={t("explorer.actions.share.sync.confirm.title")}
          size={ModalSize.MEDIUM}
          rightActions={
            <>
              <Button variant="bordered" onClick={confirmation.close}>
                {t("explorer.actions.share.sync.confirm.cancel")}
              </Button>
              <Button
                color="error"
                onClick={() => void update(true)}
                disabled={isPending}
              >
                {t("explorer.actions.share.sync.confirm.submit")}
              </Button>
            </>
          }
        >
          <div className="c__modal__content__text">
            <p>
              {t("explorer.actions.share.sync.confirm.computers", {
                title: item.title,
              })}
            </p>
            <p>{t("explorer.actions.share.sync.confirm.pending")}</p>
          </div>
        </Modal>
      )}
    </>
  );
};

/** Says that synchronizing the item is forbidden, and by which folder above it. */
export const ShareModalSyncStatus = ({ item }: { item?: Item }) => {
  const { t } = useTranslation();
  const configuration = useSyncConfiguration(item);
  const forbiddenBy = configuration?.forbidden_by;
  if (!configuration?.sync_forbidden && !forbiddenBy) {
    return null;
  }
  return (
    <p className="share-modal-sync-status" role="status">
      <Ban size={16} aria-hidden="true" />
      {forbiddenBy
        ? t("explorer.actions.share.sync.forbidden_by", {
            title: forbiddenBy.title,
          })
        : t("explorer.actions.share.sync.forbidden")}
    </p>
  );
};
