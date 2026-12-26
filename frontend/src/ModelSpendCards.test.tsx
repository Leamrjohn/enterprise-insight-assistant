// @vitest-environment jsdom
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { ApiClient } from "./api";
import { CompanySpendCard, MySpendCard } from "./components/ModelSpendCards";
import type { ModelSpend } from "./types";

const spend: ModelSpend = {
  enabled: true,
  spent: "4.10",
  cap: "5.000000",
  company: {
    spent: "12.5",
    cap: "20.000000",
    highest_cap: "50.00",
    own_cap: "20.000000",
    member_cap: "5.000000",
    members: [{ member_id: 2, user_name: "王分析", spent: "1", cap: null }],
  },
};
const off: ModelSpend = { enabled: false, spent: "0", cap: null, company: null };

afterEach(cleanup);

it("shows nothing while the caps are switched off", async () => {
  const api = new ApiClient("t");
  const load = vi.spyOn(api, "modelSpend").mockResolvedValue(off);
  const { container } = render(
    <>
      <MySpendCard api={api} />
      <CompanySpendCard api={api} onUnauthorized={() => false} />
    </>,
  );
  await waitFor(() => expect(load).toHaveBeenCalledTimes(2));
  expect(container.textContent).toBe("");
});

it("shows a member's own use and warns near the cap", async () => {
  const api = new ApiClient("t");
  vi.spyOn(api, "modelSpend").mockResolvedValue({ ...spend, company: null });
  render(<MySpendCard api={api} />);
  expect(await screen.findByText("$4.10 / $5.00，已用到八成以上")).toBeTruthy();
});

it("sends only the caps an owner changed, null for an emptied one", async () => {
  const user = userEvent.setup();
  const api = new ApiClient("t");
  vi.spyOn(api, "modelSpend").mockResolvedValue(spend);
  const raised = { ...spend, company: { ...spend.company!, own_cap: "30.000000", member_cap: null } };
  const company = vi.spyOn(api, "updateCompanyCaps").mockResolvedValue(raised);
  const member = vi.spyOn(api, "updateMemberCap").mockResolvedValue(spend);
  render(<CompanySpendCard api={api} onUnauthorized={() => false} />);

  expect(await screen.findByText("$1.00 / $5.00")).toBeTruthy(); // the default applies
  await user.clear(screen.getByLabelText("每个成员的默认上限"));
  await user.click(screen.getByRole("button", { name: "保存公司额度" }));
  await waitFor(() => expect(company).toHaveBeenCalledWith({ member: null }));
  // Another tab raised the company's cap meanwhile: the box follows it.
  await waitFor(() => expect(screen.getByLabelText<HTMLInputElement>(/^公司上限/).value).toBe("30"));
  await user.click(screen.getByRole("button", { name: "保存公司额度" }));
  expect(await screen.findByText("没有改动。")).toBeTruthy();
  expect(company).toHaveBeenCalledTimes(1);
  await user.type(await screen.findByLabelText("王分析 的单独上限"), "0");
  await user.click(screen.getByRole("button", { name: "保存 王分析 的上限" }));
  await waitFor(() => expect(member).toHaveBeenCalledWith(2, "0"));
});
