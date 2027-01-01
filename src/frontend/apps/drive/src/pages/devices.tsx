import Head from "next/head";
import { useTranslation } from "react-i18next";

import { Devices } from "@/features/devices/Devices";
import { getGlobalExplorerLayout } from "@/features/layouts/components/explorer/ExplorerLayout";

/** "My devices" (sprint 6, T094): the user's computers running Drive Desktop. */
export default function DevicesPage() {
  const { t } = useTranslation();
  return (
    <>
      <Head>
        <title>{`${t("devices.title")} - Drive`}</title>
      </Head>
      <Devices />
    </>
  );
}

DevicesPage.getLayout = getGlobalExplorerLayout;
