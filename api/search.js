import data from "../data.json";

export default function handler(req, res) {
  const q = (req.query.q || "").toLowerCase();

  let results = data.filter(user =>
    user.n?.toLowerCase().includes(q) ||
    user.u?.toLowerCase().includes(q) ||
    user.e?.toLowerCase().includes(q)
  ).slice(0, 10);

  res.status(200).json(results);
}
