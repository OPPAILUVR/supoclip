import { NextResponse } from "next/server";

import { createProxyResponse, fetchBackend } from "@/server/backend-api";
import { getServerSession } from "@/server/session";

export async function DELETE(
  _request: Request,
  { params }: { params: Promise<{ clipId: string }> }
) {
  const session = await getServerSession();
  if (!session?.user?.id) {
    return NextResponse.json({ error: "Unauthorized" }, { status: 401 });
  }

  const { clipId } = await params;
  const upstream = await fetchBackend(`/live-streamers/clips/${clipId}`, {
    method: "DELETE",
    userId: session.user.id,
  });

  return createProxyResponse(upstream);
}
