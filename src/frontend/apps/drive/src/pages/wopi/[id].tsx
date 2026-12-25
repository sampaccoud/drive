import { useEffect, useState } from "react";
import { useRouter } from "next/router";
import { useTranslation } from "react-i18next";
import { FilePreviewType, Icon, Button } from "@gouvfr-lasuite/ui-components";

import { GenericDisclaimer } from "@/features/ui/components/generic-disclaimer/GenericDisclaimer";
import { SpinnerPage } from "@/features/ui/components/spinner/SpinnerPage";
import { useItem } from "@/features/explorer/hooks/useQueries";
import { useRefreshItemCache } from "@/features/explorer/hooks/useRefreshItems";
import { itemToPreviewFile } from "@/features/explorer/utils/utils";
import { WopiEditorFrame } from "@/features/wopi/WopiEditorFrame";
import { useAuth } from "@/features/auth/Auth";

export default function WopiPage() {
  const { t } = useTranslation();
  const router = useRouter();
  const itemId = router.query.id as string;

  const { data: item, isLoading, error } = useItem(itemId);
  const refreshItemCache = useRefreshItemCache();
  const { user } = useAuth();
  // Someone has the file open in an office suite on a computer (Drive Desktop): the editor
  // opens only once the user confirms.
  const [confirmed, setConfirmed] = useState(false);

  useEffect(() => {
    if (!item) return;
    const previousTitle = document.title;
    document.title = `${item.title} - ${t("app_title")}`;
    return () => {
      document.title = previousTitle;
    };
  }, [item, t]);

  // Show spinner page if the item is loading or if the error is a 401 or 403
  // waiting for the automatic redirection to the 401/403 page.
  if (isLoading || (error && [401, 403].includes(error.code))) {
    return <SpinnerPage />;
  }

  if (!item) {
    return (
      <GenericDisclaimer
        message={t("explorer.files.not_found.description")}
        imageSrc="/assets/403-background.png"
      >
        <Button href="/" icon={<Icon name="home" />}>
          {t("403.button")}
        </Button>
      </GenericDisclaimer>
    );
  }

  const elsewhere = (item.opened_on_computers ?? []).filter(
    (presence) => presence.user_id !== user?.id,
  );
  if (elsewhere.length > 0 && !confirmed) {
    return (
      <GenericDisclaimer
        message={`${t("opened_on_computer.title", {
          names: elsewhere.map((presence) => presence.full_name).join(", "),
        })}. ${t("opened_on_computer.description")}`}
        imageSrc="/assets/403-background.png"
      >
        <Button onClick={() => setConfirmed(true)} icon={<Icon name="edit" />}>
          {t("opened_on_computer.open_anyway")}
        </Button>
        <Button variant="secondary" onClick={() => router.back()}>
          {t("opened_on_computer.back")}
        </Button>
      </GenericDisclaimer>
    );
  }

  const handleRename = (file: FilePreviewType, newName: string) => {
    refreshItemCache(file.id, { title: newName });
  };

  return (
    <div className="wopi-page">
      <WopiEditorFrame
        item={itemToPreviewFile(item)}
        onFileRename={handleRename}
      />
    </div>
  );
}
