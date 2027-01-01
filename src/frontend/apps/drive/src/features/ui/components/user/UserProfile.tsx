import {
  DropdownMenu,
  Icon,
  IconSize,
  useDropdownMenu,
  UserMenu,
  Button,
} from "@gouvfr-lasuite/ui-components";
import { useAuth } from "@/features/auth/Auth";
import { logout } from "@/features/auth/Auth";
import { LanguagePickerUserMenu } from "@/features/layouts/components/header/Header";
import { LANGUAGES } from "@/features/i18n/conf";
import { AnonymousCTA } from "../anonymous-cta/AnonymousCTA";
import { useTranslation } from "react-i18next";
import { useClipboard } from "@/hooks/useCopyToClipboard";
import { useConfig } from "@/features/config/ConfigProvider";

export const UserProfile = () => {
  const { user } = useAuth();
  return (
    <div className="user-profile">
      {user ? (
        <UserMenu
          user={user}
          logout={logout}
          actions={
            <>
              <LanguagePickerUserMenu />
              <DevicesLink />
            </>
          }
        />
      ) : (
        <>
          <AnonymousDropdownMenu />
          <AnonymousCTA />
        </>
      )}
    </div>
  );
};

/** "My devices", when Drive Desktop may sign in to this Drive (sprint 6, T094). */
const DevicesLink = () => {
  const { t } = useTranslation();
  const { config } = useConfig();
  if (!config.DESKTOP_ENABLED || !config.DEVICES_URL) {
    return null;
  }
  return (
    <Button
      variant="tertiary"
      size="small"
      icon={<Icon name="computer" size={IconSize.SMALL} />}
      href={config.DEVICES_URL}
      data-testid="user-menu-devices"
    >
      {t("devices.menu")}
    </Button>
  );
};

const AnonymousDropdownMenu = () => {
  const { isOpen, setIsOpen } = useDropdownMenu();
  const { t, i18n } = useTranslation();
  const copyToClipboard = useClipboard();

  return (
    <DropdownMenu
      isOpen={isOpen}
      onOpenChange={setIsOpen}
      options={[
        {
          icon: <Icon name="link" size={IconSize.SMALL} />,
          label: t("anonymous_dropdown_menu.copy_link"),
          callback: () => {
            copyToClipboard(window.location.href);
          },
        },
        {
          icon: <Icon name="language" size={IconSize.SMALL} />,
          label: t("anonymous_dropdown_menu.languages"),
          children: LANGUAGES.map((language) => ({
            label: language.label,
            callback: () => {
              i18n.changeLanguage(language.value);
            },
          })),
        },
      ]}
    >
      <Button
        icon={<Icon name="more_horiz" />}
        variant="tertiary"
        aria-label={t("anonymous_dropdown_menu.button")}
        onClick={() => setIsOpen(!isOpen)}
        data-testid="anonymous-dropdown-menu"
      />
    </DropdownMenu>
  );
};
