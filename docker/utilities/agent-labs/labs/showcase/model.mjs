// The only answer that JSON cannot express: the name of the search tool includes the id of the silo.
export default (mock) =>
  mock.on({ model: "lab-showcase", userMessage: "warranty", hasToolResult: false }, (req) => {
    const search = req.tools.find((tool) => tool.function.name.startsWith("search_"));
    return { toolCalls: [{ name: search.function.name, arguments: '{"query": "warranty"}' }] };
  });
