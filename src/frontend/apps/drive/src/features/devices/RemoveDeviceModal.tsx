import {
  Button,
  DecisionModalProps,
  Modal,
  ModalSize,
} from "@gouvfr-lasuite/ui-components";
import { useTranslation } from "react-i18next";

/** Asks before removing a device: what it means for that computer. */
export const RemoveDeviceModal = ({
  onDecide,
  label,
  ...props
}: DecisionModalProps & { label: string }) => {
  const { t } = useTranslation();
  return (
    <Modal
      title={t("devices.remove_title")}
      size={ModalSize.MEDIUM}
      rightActions={
        <>
          <Button
            variant="bordered"
            onClick={() => {
              onDecide(null);
              props.onClose();
            }}
          >
            {t("devices.cancel")}
          </Button>
          <Button
            color="error"
            onClick={() => {
              onDecide("yes");
              props.onClose();
            }}
          >
            {t("devices.remove")}
          </Button>
        </>
      }
      {...props}
    >
      <div className="c__modal__content__text">
        {t("devices.remove_content", { label })}
      </div>
    </Modal>
  );
};
