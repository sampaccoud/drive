import { expect, Page } from "@playwright/test";
// Importing `MultiUserTest as test` as otherwise SonarCloud.io will complain about this file having no tests.
import { clearDb, login, MultiUserTest as test } from "./utils-common";
import {
  clickToMyFiles,
  clickToSharedWithMe,
  navigateToFolder,
} from "./utils-navigate";
import { createFolderInCurrentFolder } from "./utils-item";
import {
  closeShareModal,
  getShareModal,
  openShareModal,
  shareCurrentItemWithWebkitUser,
} from "./utils/share-utils";

const moreOptions = async (page: Page) =>
  (await getShareModal(page)).getByRole("button", { name: "More options" });

const FORBID = "Forbid desktop synchronization";
const ALLOW = "Allow desktop synchronization";

const status = async (page: Page) =>
  (await getShareModal(page)).getByText("Desktop synchronization is forbidden");

const openFolder = async (page: Page, name: string) => {
  await login(page, "drive@example.com");
  await page.goto("/");
  await clickToMyFiles(page);
  await createFolderInCurrentFolder(page, name);
  await navigateToFolder(page, name, ["My files", name]);
};

test("The owner forbids desktop synchronization, then allows it again", async ({
  userA: { page },
}) => {
  await clearDb();
  await openFolder(page, "HR");
  await openShareModal(page);

  // Hidden behind the three dots: nothing else tells of it.
  await expect(await status(page)).toHaveCount(0);
  await expect(page.getByText(FORBID)).toHaveCount(0);
  await (await moreOptions(page)).click();

  // The menu stays within the modal, its right edge below the one of the dots.
  const modalBox = (await (await getShareModal(page)).boundingBox())!;
  const dotsBox = (await (await moreOptions(page)).boundingBox())!;
  const menuBox = (await page
    .getByRole("menuitem", { name: FORBID })
    .boundingBox())!;
  const right = menuBox.x + menuBox.width;
  expect(right).toBeLessThanOrEqual(modalBox.x + modalBox.width);
  expect(Math.abs(right - (dotsBox.x + dotsBox.width))).toBeLessThan(4);
  await page.getByRole("menuitem", { name: FORBID }).click();

  // It concerns everyone: a confirmation says so, and cancelling changes nothing.
  const confirmation = page.getByRole("dialog", {
    name: "Forbid desktop synchronization?",
  });
  await expect(confirmation).toContainText(
    "“HR” will be removed from the computers of everyone",
  );
  await confirmation.getByRole("button", { name: "Cancel" }).click();
  await expect(confirmation).toHaveCount(0);
  await expect(await status(page)).toHaveCount(0);

  await (await moreOptions(page)).click();
  await page.getByRole("menuitem", { name: FORBID }).click();
  await confirmation
    .getByRole("button", { name: "Forbid", exact: true })
    .click();
  await expect(await status(page)).toBeVisible();

  // Kept, and told in the folders inside, which say where it comes from.
  await page.reload();
  await openShareModal(page);
  await expect(await status(page)).toBeVisible();
  await closeShareModal(page);
  await createFolderInCurrentFolder(page, "Salaries");
  await navigateToFolder(page, "Salaries", ["My files", "HR", "Salaries"]);
  await openShareModal(page);
  await expect(await status(page)).toContainText("by the folder “HR”");
  await closeShareModal(page);

  await page.goBack();
  await openShareModal(page);
  await (await moreOptions(page)).click();
  await page.getByRole("menuitem", { name: ALLOW }).click();
  await expect(await status(page)).toHaveCount(0);
});

for (const [role, offered] of [
  ["Reader", false],
  ["Editor", false],
  ["Administrator", true],
] as const) {
  test(`${role}: the option is ${offered ? "offered" : "not offered"}`, async ({
    userA,
    userB,
  }) => {
    await clearDb();
    await login(userB.page, "user@webkit.test");
    await openFolder(userA.page, "HR");
    await shareCurrentItemWithWebkitUser(userA.page, role);

    await userB.page.goto("/");
    await clickToSharedWithMe(userB.page);
    await navigateToFolder(userB.page, "HR", ["Shared with me", "HR"]);
    const modal = await openShareModal(userB.page);
    // The footer is there: the three dots had their chance to show.
    await expect(
      modal.getByRole("button", { name: "Copy link" }),
    ).toBeVisible();
    await userB.page.waitForLoadState("networkidle");
    await expect(await moreOptions(userB.page)).toHaveCount(offered ? 1 : 0);
  });
}

test("Nothing is offered on an instance without desktop clients", async ({
  userA: { page },
}) => {
  await clearDb();
  // What such an instance answers, even to an owner (DESKTOP_ENABLED).
  let asked = 0;
  await page.route(/\/sync-configuration\/$/, (route) => {
    asked += 1;
    return route.fulfill({ status: 403, json: {} });
  });
  await page.route(/\/api\/v1\.0\/items\/[0-9a-f-]{36}\/$/, async (route) => {
    if (route.request().method() !== "GET") {
      return route.continue();
    }
    const response = await route.fetch();
    const item = await response.json();
    item.abilities.sync_configuration = false;
    return route.fulfill({ response, json: item });
  });
  await openFolder(page, "HR");
  const modal = await openShareModal(page);
  await expect(modal.getByRole("button", { name: "Copy link" })).toBeVisible();
  await page.waitForLoadState("networkidle");
  await expect(await moreOptions(page)).toHaveCount(0);
  expect(asked).toBe(0);
});

test("A refused request hides the option and leaves the page alone", async ({
  userA: { page },
}) => {
  await clearDb();
  await page.route(/\/sync-configuration\/$/, (route) =>
    route.fulfill({ status: 403, json: {} }),
  );
  await openFolder(page, "HR");
  const refused = page.waitForResponse(/\/sync-configuration\/$/);
  const modal = await openShareModal(page);
  await refused;
  await page.waitForLoadState("networkidle");
  await expect(modal.getByRole("button", { name: "Copy link" })).toBeVisible();
  await expect(await moreOptions(page)).toHaveCount(0);
});
